"""
Built-in profiler — nanosecond precision request profiling.

Uses Zig std.time.nanoTimestamp() for sub-microsecond accuracy.
Zero overhead when disabled. Per-request breakdown of middleware,
routing, handler, and SQL timing.

Usage:
    from hyperdjango import HyperApp
    app = HyperApp()

    # Profile a single route
    @app.route('GET', '/users')
    @app.profile
    def list_users(request):
        ...

    # Profile all routes
    app.profiling = True

    # Access profile data
    # Response includes X-Profile header with timing breakdown
    # Example: X-Profile: total=1.2ms handler=0.8ms sql=0.3ms(2q) middleware=0.1ms
"""

import contextvars
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import Any

from hyperdjango._hyperdjango_native import (
    _profiler_diff_nanos,
    _profiler_nanos,
)
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.timedeltas import DeltaStyle, naturaldelta


def nanos() -> int:
    """Get current nanosecond timestamp (monotonic)."""
    return _profiler_nanos()


def elapsed_nanos(start: int) -> int:
    """Get elapsed nanoseconds since start."""
    return _profiler_diff_nanos(start)


@dataclass(slots=True)
class SQLQuery:
    """A single profiled SQL query."""

    sql: str
    duration_ns: int
    params: tuple | None = None


@dataclass(slots=True, init=False)
class RequestProfile:
    """Complete profile for a single request.

    Built once per profiled request, so the constructor is written out: the
    generated one reads the query list's default factory, and the sentinel
    that goes with it, out of shared closure cells.
    """

    method: str = ""
    path: str = ""
    start_ns: int = 0
    total_ns: int = 0
    middleware_ns: int = 0
    routing_ns: int = 0
    handler_ns: int = 0
    sql_total_ns: int = 0
    sql_queries: list[SQLQuery] = field(default_factory=list)

    def __init__(
        self,
        method: str = "",
        path: str = "",
        start_ns: int = 0,
        total_ns: int = 0,
        middleware_ns: int = 0,
        routing_ns: int = 0,
        handler_ns: int = 0,
        sql_total_ns: int = 0,
        sql_queries: list[SQLQuery] | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        ``sql_queries=None`` means "not given" — the fresh empty list.
        """
        self.method = method
        self.path = path
        self.start_ns = start_ns
        self.total_ns = total_ns
        self.middleware_ns = middleware_ns
        self.routing_ns = routing_ns
        self.handler_ns = handler_ns
        self.sql_total_ns = sql_total_ns
        self.sql_queries = [] if sql_queries is None else sql_queries

    @property
    def sql_count(self) -> int:
        return len(self.sql_queries)

    def to_header(self) -> str:
        """Format as X-Profile header value."""
        parts = [
            f"total={naturaldelta(self.total_ns / 1_000_000_000, style=DeltaStyle.PRECISE)}"
        ]
        if self.handler_ns:
            parts.append(
                f"handler={naturaldelta(self.handler_ns / 1_000_000_000, style=DeltaStyle.PRECISE)}"
            )
        if self.sql_total_ns:
            parts.append(
                f"sql={naturaldelta(self.sql_total_ns / 1_000_000_000, style=DeltaStyle.PRECISE)}({self.sql_count}q)"
            )
        if self.middleware_ns:
            parts.append(
                f"middleware={naturaldelta(self.middleware_ns / 1_000_000_000, style=DeltaStyle.PRECISE)}"
            )
        if self.routing_ns:
            parts.append(
                f"routing={naturaldelta(self.routing_ns / 1_000_000_000, style=DeltaStyle.PRECISE)}"
            )
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """Full profile as dict (for JSON response)."""
        return {
            "method": self.method,
            "path": self.path,
            "total_ns": self.total_ns,
            "total": naturaldelta(
                self.total_ns / 1_000_000_000, style=DeltaStyle.PRECISE
            ),
            "middleware_ns": self.middleware_ns,
            "routing_ns": self.routing_ns,
            "handler_ns": self.handler_ns,
            "sql_total_ns": self.sql_total_ns,
            "sql_count": self.sql_count,
            "queries": [
                {
                    "sql": q.sql[:200],
                    "duration_ns": q.duration_ns,
                    "duration": naturaldelta(
                        q.duration_ns / 1_000_000_000, style=DeltaStyle.PRECISE
                    ),
                }
                for q in self.sql_queries
            ],
        }

    def to_collapsed_stack(self) -> str:
        """Format as collapsed stack for flame graph (speedscope compatible).

        Each line: stack_frame;stack_frame count
        """
        lines = []
        if self.middleware_ns:
            lines.append(f"request;middleware {self.middleware_ns}")
        if self.routing_ns:
            lines.append(f"request;routing {self.routing_ns}")
        if self.handler_ns:
            handler_non_sql = self.handler_ns - self.sql_total_ns
            if handler_non_sql > 0:
                lines.append(f"request;handler;python {handler_non_sql}")
            for i, q in enumerate(self.sql_queries):
                # Truncate SQL for readability
                sql_label = q.sql[:60].replace(";", ",").replace("\n", " ")
                lines.append(f"request;handler;sql;{sql_label} {q.duration_ns}")
        return "\n".join(lines)


# Per-request profile storage — ONE authority, a ContextVar.
#
# A profile belongs to a request, not to the OS thread that happens to be
# carrying it. The ContextVar gets that right on every loop shape: request
# state isolated per asyncio Task, so on a multiplexing reactor (or when a
# profile is started on the shared WS loop) task A's spans and SQL cannot bleed
# into task B's profile. Under thread-per-request HTTP it reads the same,
# because there is then exactly one Task per thread.
#
# `database.py`'s per-query path reads this directly (the tracking gate and the
# per-query append). It used to read a per-THREAD mirror of this variable
# instead, which is what made two requests multiplexed on one thread attribute
# each other's SQL: request B's `start_profile` overwrote A's mirror, every
# query A issued after that landed in B's `sql_queries`, and B's `end_profile`
# cleared the mirror so A's remaining queries landed nowhere.
#
# PINNED: the per-query path loads this module-level name, and an unpinned name
# costs a reference count every serving thread contends for — the same shared
# touch the latch below exists to avoid, paid on the read that reaches the
# variable rather than inside it. The variable lives for the process; the
# profile it holds is per-request and stays an ordinary object.
_current_profile: contextvars.ContextVar[RequestProfile | None] = immortal(
    contextvars.ContextVar("hyperdjango_current_profile", default=None)
)

# Has this process ever opened a request profile? The query path reads this
# BEFORE it reads the ContextVar, and a process that never profiles therefore
# never reads the ContextVar at all.
#
# It is worth a flag because `ContextVar.get` is not free under threads: it
# caches its answer on the ContextVar object itself, keyed by the reading
# thread, so with N threads reading one variable every get misses that cache
# and writes it again — a shared object written on a per-query path, which is
# the one thing the hot paths here are designed never to do. Measured: the
# tracking gate fell from 7.18M to 4.26M ops/s across 8 threads when it read
# the ContextVar unconditionally.
#
# It latches rather than counting open profiles: a counter has to be decremented
# by exactly the flow that incremented it, and a profile abandoned without
# `end_profile` would then leave the count wrong forever. Latched, the worst
# case is that a process which profiled once keeps reading the ContextVar,
# which is what it did continuously before this existed. Nothing resets it.
_profiling_ever_started: bool = False


def get_current_profile() -> RequestProfile | None:
    """Get the profile for the current request (if profiling is active)."""
    return _current_profile.get()


def start_profile(method: str = "", path: str = "") -> RequestProfile:
    """Start profiling the current request."""
    global _profiling_ever_started
    profile = RequestProfile(method=method, path=path, start_ns=nanos())
    _current_profile.set(profile)
    _profiling_ever_started = True
    return profile


def end_profile() -> RequestProfile | None:
    """End profiling and return the completed profile."""
    profile = _current_profile.get()
    if profile is not None:
        profile.total_ns = elapsed_nanos(profile.start_ns)
        _current_profile.set(None)
    return profile


def record_sql(sql: str, duration_ns: int, params: tuple | None = None):
    """Record a SQL query in the current profile."""
    profile = get_current_profile()
    if profile is not None:
        profile.sql_queries.append(
            SQLQuery(sql=sql, duration_ns=duration_ns, params=params)
        )
        profile.sql_total_ns += duration_ns


def profile_handler(func: Callable) -> Callable:
    """Decorator to profile a route handler.

    Wraps the handler to measure execution time and add X-Profile header.
    """

    @wraps(func)
    def wrapper(request, *args, **kwargs):
        prof = start_profile(
            method=request.method,
            path=request.path,
        )

        handler_start = nanos()
        response = func(request, *args, **kwargs)
        prof.handler_ns = elapsed_nanos(handler_start)

        completed = end_profile()
        if completed is not None:
            # Add X-Profile header to response
            header_val = completed.to_header()
            if hasattr(response, "headers"):
                response.headers["X-Profile"] = header_val
            elif hasattr(response, "__setitem__"):
                response["X-Profile"] = header_val

        return response

    wrapper._profiled = True
    return wrapper


@dataclass(slots=True)
class ProfileStore:
    """Stores recent request profiles for analysis.

    Thread-safe ring buffer of the last N profiles.
    """

    max_profiles: int = 1000
    _profiles: list[RequestProfile] = field(default_factory=list, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, profile: RequestProfile):
        with self._lock:
            self._profiles.append(profile)
            if len(self._profiles) > self.max_profiles:
                self._profiles = self._profiles[-self.max_profiles :]

    def get_all(self) -> list[RequestProfile]:
        with self._lock:
            return list(self._profiles)

    def get_slowest(self, n: int = 10) -> list[RequestProfile]:
        with self._lock:
            return sorted(self._profiles, key=lambda p: p.total_ns, reverse=True)[:n]

    def get_flame_graph(self) -> str:
        """Generate collapsed stack format for all stored profiles."""
        with self._lock:
            return "\n".join(
                p.to_collapsed_stack() for p in self._profiles if p.total_ns > 0
            )

    def clear(self):
        with self._lock:
            self._profiles.clear()


# Global profile store
_store = ProfileStore()


def get_store() -> ProfileStore:
    """Get the global profile store."""
    return _store


# The record a profiled request accumulates into. Built per request when
# profiling is on, and read through its class for every field it does not
# store — so the class and its MRO are pinned like every other request-path
# class.
pin_class(RequestProfile)
