"""How big this process's database connection pool is — the one answer.

``capacity.resolve_pool_size`` is the pure equation; this module gathers the
settings it needs. It lives beside ``capacity`` rather than in
``hyperdjango.database`` because the Django backend's connection
(``hyperdjango.db.pgzig_connection``) sizes its pool by it too, and
``hyperdjango.database`` imports that module's error hierarchy: reading the
size from ``hyperdjango.database`` made the two import each other, which is
why the backend used to import it inside ``_create_pool``. Depending only on
``capacity`` and ``conf``, this module is importable from both at module top.
``hyperdjango.database`` re-exports every name here.
"""

from __future__ import annotations

import os

from hyperdjango.capacity import (
    WORKER_AUTO_MIN,
    PoolCapacity,
    ThreadCapacity,
    ThreadCountSource,
    detect_cores,
    resolve_pool_size,
)
from hyperdjango.conf import get_setting, resolve_thread_count

__all__ = ["db_offload_worker_count", "resolve_pool_capacity"]


def db_offload_worker_count() -> int:
    """Resolve the DB offload executor size (max concurrent offloaded
    round-trips) via the settings system.

    `DB_OFFLOAD_WORKERS` (Django setting / `HYPER_DB_OFFLOAD_WORKERS` env /
    DEFAULTS); 0 = auto = min(cpu_count, 8) — the scale of the shared WS
    loop pool. Folded into the pool budget by
    `resolve_pool_capacity` so offload connections fit.
    """
    try:
        configured = int(get_setting("DB_OFFLOAD_WORKERS") or 0)
    except ValueError, TypeError:
        configured = 0
    if configured > 0:
        return configured
    return min(os.cpu_count() or 4, 8)


def _fallback_thread_capacity() -> ThreadCapacity:
    """Worker capacity to size the pool against when the settings system cannot
    answer — very-early import, before Django/env overrides are loaded. The
    shipped worker default, so the pool is still produced by the one equation
    rather than by a second hardcoded number."""
    return ThreadCapacity(
        requested=0,
        resolved=WORKER_AUTO_MIN,
        source=ThreadCountSource.AUTO,
        cores=detect_cores(),
        budget=WORKER_AUTO_MIN,
        reason="settings unavailable — shipped worker default",
    )


def resolve_pool_capacity(max_size: int | None = None) -> PoolCapacity:
    """How big this process's connection pool is, and why — the ONE answer.

    Gathers the settings the pool equation needs and hands them to the pure
    `capacity.resolve_pool_size`. Everything that must agree with the pool the
    process actually creates calls THIS: `Database.__init__` to size it, and
    `hyper doctor` to report on it. The doctor used to compute its own
    `min(max(cpu_count * 2, 32), 128)` — the native auto-tune formula — and
    report that; since `Database` always passes an explicit size the auto-tune
    never ran, so on any machine where the two disagreed the doctor's verdict
    described a pool that did not exist.

    * `max_size` is a caller's explicit `Database(max_size=N)`; None means
      none was given.
    * `POOL_SIZE` (Django override / `HYPER_POOL_SIZE`) is the operator's
      number for the process.
    * Otherwise the size is derived: one connection per worker thread that can
      pin one (`resolve_thread_count().resolved`, which is what the native
      server starts, not what `THREAD_POOL_SIZE` asked for), plus headroom for
      the callers that hit the pool without owning a worker slot, plus the DB
      off-loop executor's slots (`db_offload_worker_count`) so an offloaded
      round-trip cannot over-subscribe PostgreSQL. Those executor slots are a
      ceiling, not an allocation — an HTTP-only application never creates the
      executor and never opens them.

    Falls back to a derived size against the default worker count if settings
    are not yet initialized, which happens during very-early module import
    before conf.py has loaded Django / env overrides.
    """
    try:
        threads = resolve_thread_count()
        configured = int(get_setting("POOL_SIZE") or 0)
        offload = db_offload_worker_count()
    # blind-except: pool-size resolution can run during very-early import, before conf.py/Django/env settings are loaded (the settings read may fail, or a setting may be unparseable); fall back to the shipped worker default so the pool is still sized by the same equation.
    except Exception:
        threads, configured, offload = _fallback_thread_capacity(), 0, 0
    return resolve_pool_size(threads, max_size, configured, offload)
