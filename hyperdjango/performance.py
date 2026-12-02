"""
Performance monitoring middleware — query tracking, slow query detection, N+1 alerts.

Tracks all database queries per request, detects N+1 patterns, and provides
a dashboard endpoint for monitoring.

Usage:
    from hyperdjango.performance import PerformanceMiddleware

    perf = PerformanceMiddleware(slow_query_threshold_ms=100)
    app.use(perf)

    # Dashboard at /debug/performance
    # Per-request stats via X-Query-Count, X-Query-Time headers
"""

import contextvars
import itertools
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from threading import get_ident
from typing import ClassVar

from hyperdjango.clock import unix_time
from hyperdjango.conf import get_setting, resolve_thread_count
from hyperdjango.immortal import immortal
from hyperdjango.middleware.ordering import MiddlewareOrder
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.response import Response
from hyperdjango.threadstate import thread_slot

# Per-request query state held in ContextVars, NOT threading.local. A single
# event loop serves many concurrent requests on ONE thread: while request A is
# suspended on `await call_next`, request B runs on the same thread. With
# threading.local they would share state, so B opening its window would reset
# A's queries and cross-attribute them. ContextVars are copied per asyncio Task
# and survive across await points, so each request sees only its own state.
#
# _perf_queries holds the list of (raw_sql, duration_ms) tuples for the current
# request (raw SQL, not normalized — most queries don't repeat, so normalization
# happens once per UNIQUE raw SQL in the response handler, off the hot path).
# _perf_in_request gates writes: record_query is a no-op when it's False so
# background queries (pool heartbeat, etc.) don't leak into a tracked request.
#
# Both are PINNED. `record_query` loads both names on every query a tracked
# request issues, and a module-level name whose value is an ordinary object
# costs a reference count all twenty-four serving threads contend for — which
# is the shared touch this file went to ContextVars to avoid in the first
# place. The variables live for the process; the list and the flag they hold
# are per-request and stay ordinary objects.
_perf_queries: contextvars.ContextVar[list[tuple[str, float]] | None] = immortal(
    contextvars.ContextVar("_perf_queries", default=None)
)
_perf_in_request: contextvars.ContextVar[bool] = immortal(
    contextvars.ContextVar("_perf_in_request", default=False)
)


@dataclass
class QueryRecord:
    """Single query execution record.

    Only allocated for slow queries inside the response handler — never on
    the record_query hot path. A dataclass so callers can read named fields
    off ``PerformanceMiddleware._history[].slow_queries``.
    """

    sql: str
    duration_ms: float
    timestamp: float
    stacktrace: str = ""


#: Loose-table slots beyond the worker count. The threads that record queries
#: outside a request window are the platform's own — the pool heartbeat, task
#: workers, the slow-query writer, the metering flusher, the channel listener —
#: plus whatever the application starts. Sixteen covers them without making the
#: table something worth sizing per deployment.
LOOSE_TABLE_RESERVE = 16

#: Queries one loose slot keeps. A request drains its slot at the end of the
#: request, so this only ever fills for a thread that never serves one; the
#: newest entries are the ones a drain would want, so the oldest are dropped.
LOOSE_BUCKET_MAX = 64


@dataclass(slots=True)
class _LooseBucket:
    """One slot of the fixed loose-query table: whose queries, and which.

    Queries recorded outside a request window used to go into a dict keyed by
    the recording thread, and nothing ever removed an entry. That dict is
    drained by a request served ON THAT THREAD, and a background thread never
    serves one, so every query the pool heartbeat, the task workers, the
    slow-query writer and the metering flusher ever ran stayed in memory for
    the life of the process — full SQL text included, twelve thousand tuples
    from six threads in the measurement that found it.

    So the table is fixed: one slot per resolvable thread plus a reserve,
    indexed by ``get_ident() % len(table)``, and a slot whose key does not
    match the recorder belongs to somebody else and is taken over. Nothing
    grows: a slot holds at most ``LOOSE_BUCKET_MAX`` entries, and the number of
    slots is decided once. The contract this path exists for — a query recorded
    with an explicit request id, or on a thread that is about to serve a
    request, is attributed to that request — is unchanged, because that drain
    happens within the request that recorded it.

    ``key`` is the ``get_ident()`` value (or the explicit request id) the
    entries belong to; 0 means the slot has never been used or has been
    drained.
    """

    key: int = 0
    queries: deque[tuple[str, float]] = field(
        default_factory=lambda: deque(maxlen=LOOSE_BUCKET_MAX)
    )


@dataclass
class RequestStats:
    """Query stats for a single request."""

    path: str
    method: str
    query_count: int
    total_query_ms: float
    slow_queries: list[QueryRecord]
    n_plus_one: list[str]  # SQL patterns detected as N+1
    timestamp: float


#: This thread's shards, one per PerformanceMiddleware instance, keyed by the
#: instance's serial number (an int: the thread's table never keeps a
#: middleware alive).
_SHARDS_SLOT = thread_slot("performance.middleware_shards")

#: One serial per middleware instance, so a shard is never matched to a later
#: instance that happened to reuse a collected one's id().
_SERIALS = itertools.count(1)


@dataclass(slots=True)
class _ThreadShard:
    """One thread's share of one middleware's counters and request history.

    Written only by the thread that owns it, so every update is a plain store
    on an object no other thread writes. The dashboard merges the shards when
    it is read. One shared lock taken per query AND per request held about
    a quarter of every server thread's CPU samples under wrk (Tachyon, CPU
    mode, bookstore list) — the history ring was also re-sliced under it,
    copying up to max_history entries per request.
    """

    history: deque[RequestStats]
    total_queries: int = 0
    slow_count: int = 0
    total_requests: int = 0
    n_plus_one_count: int = 0


@dataclass
class PerformanceMiddleware:
    """Track query performance per request.

    Features:
    - Per-request query count and total time (X-Query-Count, X-Query-Time headers)
    - Slow query detection (configurable threshold)
    - N+1 query pattern detection (same SQL repeated > threshold times)
    - Ring buffer of recent request stats (for dashboard)
    - Thread-safe
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it counts the queries its own request window "
            "produced. Where it sits decides WHAT is measured, not whether "
            "the measurement is correct."
        )
    )

    slow_query_threshold_ms: float = 100.0
    n_plus_one_threshold: int = 5
    max_history: int = 1000
    dashboard_path: str = "/debug/performance"
    enabled: bool = True

    # Internal state (not init params)
    #: Every thread's shard of this instance, appended once per thread under
    #: _lock and read (copied) by the dashboard.
    _shards: list[_ThreadShard] = field(default_factory=list, init=False, repr=False)
    _serial: int = field(default=0, init=False, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Loose-mode table: queries recorded outside a tracked request window. A
    # fixed table, not a dict — see _LooseBucket. Normal requests never touch
    # it: record_query goes through the _perf_queries ContextVar on the fast
    # path. Sized once in __post_init__ and never resized.
    _loose_table: list[_LooseBucket] = field(
        default_factory=list, init=False, repr=False
    )
    # The loose path's own counters (background threads, explicit request
    # ids — rare), kept under _lock with the loose table.
    _loose_queries: int = field(default=0, init=False, repr=False)
    _loose_slow: int = field(default=0, init=False, repr=False)

    def __post_init__(self):
        self._serial = next(_SERIALS)
        # One slot per worker thread the platform resolves, plus the reserve
        # for the threads that are not workers. resolve_thread_count() is the
        # one authority for that number, and it is asked once here rather than
        # per query.
        slots = resolve_thread_count().resolved + LOOSE_TABLE_RESERVE
        self._loose_table = [_LooseBucket() for _ in range(slots)]
        # Wire settings if fields are at their defaults
        setting_history = get_setting("PERFORMANCE_HISTORY_SIZE")
        if self.max_history == 1000 and setting_history != 1000:
            self.max_history = int(setting_history)
        setting_n1 = get_setting("PERFORMANCE_N_PLUS_ONE_THRESHOLD")
        if self.n_plus_one_threshold == 5 and setting_n1 != 5:
            self.n_plus_one_threshold = int(setting_n1)

    def record_query(self, sql: str, duration_ms: float, request_id: int | None = None):
        """Record a query execution. Called by the database layer.

        Hot path: appends a (sql, duration_ms) tuple to the per-thread queue
        with no locks, no dataclass allocation, no SQL normalization. All
        aggregation (N+1 detection, normalization, slow query records) is
        deferred to __call__ where it runs once per request, not once per
        query.

        Loose path: when `request_id` is explicitly provided OR no request
        window is open (in_request is False), the query lands in the fixed
        loose table under a single lock acquisition — one slot per thread the
        platform resolves, bounded in both directions, never grown. This path
        exists to keep the explicit-request-id contract working and to count
        the queries the platform's own background threads make.
        """
        if not self.enabled:
            return
        # Fast path: inside a tracked request, append to this request's own
        # ContextVar list and count on this thread's own shard — no lock and
        # no shared write anywhere (the loose path below keeps its own
        # counters under self._lock).
        if request_id is None and _perf_in_request.get():
            queue = _perf_queries.get()
            if queue is not None:
                queue.append((sql, duration_ms))
            shard = self._shard()
            shard.total_queries += 1
            if duration_ms > self.slow_query_threshold_ms:
                shard.slow_count += 1
            return
        # Loose path: park the query in this thread's slot so __call__ can
        # drain it later. The key is get_ident(), not id(thread): a thread
        # object's ADDRESS is recycled by CPython, so a request-serving thread
        # could land on a dead background thread's key and drain its backlog as
        # its own request's queries.
        rid = request_id if request_id is not None else get_ident()
        bucket = self._loose_table[rid % len(self._loose_table)]
        with self._lock:
            if bucket.key != rid:
                # The slot belonged to another thread (or another explicit
                # request id). Whoever it was is not coming back for it — a
                # request drains its own slot at the end of the request — so
                # the slot is taken over rather than added to.
                bucket.key = rid
                bucket.queries.clear()
            bucket.queries.append((sql, duration_ms))
            self._loose_queries += 1
            if duration_ms > self.slow_query_threshold_ms:
                self._loose_slow += 1

    def _shard(self) -> _ThreadShard:
        """This thread's shard of this instance, made on its first use."""
        mine: dict[int, _ThreadShard] | None = _tls_get(_SHARDS_SLOT)
        if mine is None:
            mine = {}
            _tls_set(_SHARDS_SLOT, mine)
        shard = mine.get(self._serial)
        if shard is None:
            shard = _ThreadShard(history=deque(maxlen=self.max_history))
            mine[self._serial] = shard
            with self._lock:
                self._shards.append(shard)
        return shard

    def _all_shards(self) -> list[_ThreadShard]:
        with self._lock:
            return list(self._shards)

    # The aggregate view, merged when it is READ (the dashboard, tests).
    @property
    def _total_queries(self) -> int:
        return self._loose_queries + sum(s.total_queries for s in self._all_shards())

    @property
    def _slow_count(self) -> int:
        return self._loose_slow + sum(s.slow_count for s in self._all_shards())

    @property
    def _total_requests(self) -> int:
        return sum(s.total_requests for s in self._all_shards())

    @property
    def _n_plus_one_count(self) -> int:
        return sum(s.n_plus_one_count for s in self._all_shards())

    @property
    def _history(self) -> list[RequestStats]:
        """The most recent max_history requests across every thread, oldest
        first."""
        merged = [stats for s in self._all_shards() for stats in list(s.history)]
        merged.sort(key=lambda stats: stats.timestamp)
        return merged[-self.max_history :]

    def get_stats(
        self,
    ) -> dict[str, int | float | list[dict[str, str | float]] | list[str]]:
        """Get aggregate performance statistics."""
        total_queries = self._total_queries
        total_requests = self._total_requests
        avg_queries = (total_queries / total_requests) if total_requests > 0 else 0
        slow_queries: list[QueryRecord] = []
        n_plus_one_patterns: list[str] = []
        for stats in self._history[-100:]:
            slow_queries.extend(stats.slow_queries)
            n_plus_one_patterns.extend(stats.n_plus_one)
        return {
            "total_requests": total_requests,
            "total_queries": total_queries,
            "avg_queries_per_request": round(avg_queries, 1),
            "slow_query_count": self._slow_count,
            "n_plus_one_count": self._n_plus_one_count,
            "recent_slow_queries": [
                {"sql": q.sql[:200], "duration_ms": round(q.duration_ms, 2)}
                for q in sorted(slow_queries, key=lambda x: -x.duration_ms)[:20]
            ],
            "recent_n_plus_one": list(set(n_plus_one_patterns))[:20],
        }

    async def __call__(self, request, call_next):
        """Middleware: track queries for this request, add headers."""
        if not self.enabled:
            return await call_next(request)

        # Dashboard endpoint
        if request.path == self.dashboard_path and request.method == "GET":
            return self._dashboard_response()

        # JSON stats endpoint
        if request.path == f"{self.dashboard_path}/json" and request.method == "GET":
            return Response.json(self.get_stats())

        # Open the per-request query collection window. record_query appends
        # (sql, duration_ms) tuples to this task's own `queries` list (held in
        # the _perf_queries ContextVar) until `in_request` flips back to False
        # in the finally. Because the ContextVar is task-local, a concurrent
        # request on the same event-loop thread has its own independent window.
        queries: list[tuple[str, float]] = []
        _perf_queries.set(queries)
        _perf_in_request.set(True)
        rid = get_ident()
        try:
            response = await call_next(request)
        finally:
            _perf_in_request.set(False)
            _perf_queries.set(None)

        # Drain any queries recorded via the loose path for this thread. The
        # common case is a slot this thread does not own, which costs one list
        # index and one attribute read and takes no lock.
        bucket = self._loose_table[rid % len(self._loose_table)]
        if bucket.key == rid:
            with self._lock:
                loose = list(bucket.queries)
                bucket.queries.clear()
                bucket.key = 0
            if loose:
                queries = list(queries) + loose

        query_count = len(queries)
        if query_count == 0:
            total_query_ms = 0.0
            slow_queries: list[QueryRecord] = []
            n_plus_one: list[str] = []
        else:
            total_query_ms = 0.0
            raw_counts: dict[str, int] = {}
            slow_threshold = self.slow_query_threshold_ms
            slow_raw: list[tuple[str, float]] = []
            for sql, duration_ms in queries:
                total_query_ms += duration_ms
                raw_counts[sql] = raw_counts.get(sql, 0) + 1
                if duration_ms > slow_threshold:
                    slow_raw.append((sql, duration_ms))

            # Normalize SQL once per unique raw query, then aggregate counts
            # under the normalized key. This collapses queries like
            # "WHERE id = 1" and "WHERE id = 2" into a single N+1 pattern.
            if len(raw_counts) == 1:
                only_sql, only_count = next(iter(raw_counts.items()))
                if only_count >= self.n_plus_one_threshold:
                    n_plus_one = [_normalize_sql(only_sql)]
                else:
                    n_plus_one = []
            else:
                norm_counts: dict[str, int] = {}
                for raw_sql, count in raw_counts.items():
                    norm = _normalize_sql(raw_sql)
                    norm_counts[norm] = norm_counts.get(norm, 0) + count
                n_plus_one = [
                    norm
                    for norm, count in norm_counts.items()
                    if count >= self.n_plus_one_threshold
                ]

            # Build QueryRecord dataclass instances only for slow queries —
            # these are rare outside of an actual incident.
            if slow_raw:
                ts = unix_time()
                slow_queries = [
                    QueryRecord(sql=_normalize_sql(s), duration_ms=d, timestamp=ts)
                    for s, d in slow_raw
                ]
            else:
                slow_queries = []

        stats = RequestStats(
            path=request.path,
            method=request.method,
            query_count=query_count,
            total_query_ms=total_query_ms,
            slow_queries=slow_queries,
            n_plus_one=n_plus_one,
            timestamp=unix_time(),
        )
        shard = self._shard()
        shard.total_requests += 1
        if n_plus_one:
            shard.n_plus_one_count += len(n_plus_one)
        # A bounded deque: the oldest entry falls off in O(1).
        shard.history.append(stats)

        response.headers["X-Query-Count"] = str(query_count)
        response.headers["X-Query-Time"] = f"{total_query_ms:.1f}ms"
        if n_plus_one:
            response.headers["X-N-Plus-One"] = str(len(n_plus_one))

        return response

    def _dashboard_response(self):
        """Render HTML performance dashboard."""
        stats = self.get_stats()
        html = f"""<!DOCTYPE html>
<html><head><title>Performance Dashboard</title>
<style>
body {{ font-family: system-ui; max-width: 900px; margin: 2em auto; padding: 0 1em; }}
h1 {{ color: #333; }} table {{ border-collapse: collapse; width: 100%; margin: 1em 0; }}
th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
th {{ background: #f5f5f5; }} .warn {{ color: #e67e22; }} .error {{ color: #e74c3c; }}
.stat {{ font-size: 2em; font-weight: bold; color: #2c3e50; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 1em; margin: 1em 0; }}
.card {{ background: #f8f9fa; border-radius: 8px; padding: 1em; text-align: center; }}
</style></head><body>
<h1>Performance Dashboard</h1>
<div class="grid">
  <div class="card"><div class="stat">{stats["total_requests"]}</div>Total Requests</div>
  <div class="card"><div class="stat">{stats["total_queries"]}</div>Total Queries</div>
  <div class="card"><div class="stat">{stats["avg_queries_per_request"]}</div>Avg Queries/Req</div>
  <div class="card"><div class="stat {"error" if stats["slow_query_count"] > 0 else ""}">{stats["slow_query_count"]}</div>Slow Queries</div>
  <div class="card"><div class="stat {"error" if stats["n_plus_one_count"] > 0 else ""}">{stats["n_plus_one_count"]}</div>N+1 Patterns</div>
</div>"""

        if stats["recent_slow_queries"]:
            html += "<h2>Recent Slow Queries</h2><table><tr><th>SQL</th><th>Duration</th></tr>"
            for q in stats["recent_slow_queries"]:
                html += f"<tr><td><code>{q['sql']}</code></td><td class='warn'>{q['duration_ms']}ms</td></tr>"
            html += "</table>"

        if stats["recent_n_plus_one"]:
            html += "<h2>N+1 Query Patterns</h2><table><tr><th>SQL Pattern</th></tr>"
            for sql in stats["recent_n_plus_one"]:
                html += f"<tr><td class='error'><code>{sql[:200]}</code></td></tr>"
            html += "</table>"

        html += f"""
<p style="color:#999; margin-top:2em">Auto-refresh: <a href="{self.dashboard_path}">reload</a> |
JSON: <a href="{self.dashboard_path}/json">API</a></p>
</body></html>"""
        return Response.html(html)


# Precompiled patterns: avoids re's internal cache lookup on every call and
# lets the C-level Pattern.sub fast path engage directly.
_SQL_STRING_LITERAL_RE = immortal(re.compile(r"'[^']*'"))
_SQL_NUMBER_LITERAL_RE = immortal(re.compile(r"\b\d+\b"))


def _normalize_sql(sql: str) -> str:
    """Normalize SQL for pattern matching — replace literal values with ?."""
    return _SQL_NUMBER_LITERAL_RE.sub(
        "?", _SQL_STRING_LITERAL_RE.sub("'?'", sql)
    ).strip()


# Global singleton for easy access from database layer
_perf_middleware: PerformanceMiddleware | None = None


def get_perf_middleware() -> PerformanceMiddleware | None:
    """Get the global performance middleware instance."""
    return _perf_middleware


def set_perf_middleware(mw: PerformanceMiddleware):
    """Set the global performance middleware instance."""
    global _perf_middleware
    _perf_middleware = mw
