"""Machine-capacity detection and self-scaling worker count — the Python
mirror of the native server's equations in ``zig/src/server.zig``.

The native HTTP server sizes its worker pool from usable CPU capacity when
the operator hasn't pinned ``HYPER_THREAD_POOL_SIZE``. Anything on the Python
side that must be sized to match the running server — chiefly the database
connection pool, which needs one connection per worker that pins one — has to
resolve the SAME number, or a big machine runs (say) 128 server workers
against a 24-connection pool and DB-backed handlers fail with an
undersized-pool error.

So this module reproduces the native equation exactly. The constants below
MUST equal their Zig counterparts (``DEFAULT_POOL_SIZE``,
``WORKER_AUTO_CEILING``, ``WORKER_HARD_MAX``); ``test_capacity_scaling`` pins
that lockstep. Nothing here reads the environment: the equation takes the CPU
budget as an argument and the settings system supplies it, so a budget set in
Django settings reaches the same place a ``HYPER_CPU_BUDGET`` variable does.

What this module does NOT do is answer "how many worker threads is this
process running". That answer needs a setting as well as a machine, and the
settings system imports this module, so the question is answered one level up
by :func:`hyperdjango.conf.resolve_thread_count`, which combines the equation
here with ``THREAD_POOL_SIZE`` and returns the :class:`ThreadCapacity` below.
Every consumer that means "how many request threads will actually run" calls
that; ``get_setting("THREAD_POOL_SIZE")`` means only "what did the operator
ask for".
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

from hyperdjango.enums import StrEnum

# Lockstep with zig/src/server.zig — see module docstring.
WORKER_AUTO_MIN = 24  # DEFAULT_POOL_SIZE: floor; never size below the historic default
WORKER_AUTO_CEILING = 512  # auto never exceeds this; an explicit override may
WORKER_HARD_MAX = 4096  # clamp for an explicit override (guards a fat-finger)


def detect_cores() -> int:
    """Usable core count. Prefers the affinity-aware count so that inside a
    cpuset/cgroup (a container pinned to N of many host cores) it reports N —
    matching the native side's ``sched_getaffinity``-based detection."""
    # dynamic-attr: os.sched_getaffinity is a platform-conditional stdlib attribute — absent on macOS/Windows — so its presence must be probed, not assumed.
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity is not None:
        try:
            return max(len(affinity(0)), 1)
        except OSError:
            pass
    return os.cpu_count() or WORKER_AUTO_MIN


def _scale(cores: int, frac: float) -> int:
    """Scale ``cores`` by a fraction; only finite fractions in (0, 1] apply,
    anything else falls back to all cores. Result floored at 1."""
    if not math.isfinite(frac) or frac <= 0 or frac > 1.0:
        return cores
    return max(math.ceil(cores * frac), 1)


def cpu_budget(spec: str) -> int:
    """How much of the detected machine to use, from a budget spelling.

    Empty = all cores. A fraction (``0.5``) or percent (``50%``) scales the
    core count; a bare integer (``8``) is an absolute core budget. The spelling
    is the ``CPU_BUDGET`` setting, which is what the Zig side reads as
    ``HYPER_CPU_BUDGET`` — the parsing here mirrors ``cpuBudget`` in
    ``server.zig`` exactly.
    """
    cores = detect_cores()
    if not spec:
        return cores
    raw = spec.strip()
    if raw.endswith("%"):
        try:
            return _scale(cores, float(raw[:-1]) / 100.0)
        except ValueError:
            return cores
    if "." in raw:
        try:
            return _scale(cores, float(raw))
        except ValueError:
            return cores
    try:
        n = int(raw)
    except ValueError:
        return cores
    return cores if n <= 0 else min(n, cores)


def auto_workers(budget: int) -> int:
    """Auto worker count from the CPU budget: at least the historic default
    (so small machines are unchanged), at most the auto ceiling."""
    return min(max(budget, WORKER_AUTO_MIN), WORKER_AUTO_CEILING)


class ThreadCountSource(StrEnum):
    """Where a resolved worker count came from."""

    PINNED = "pinned"  # the operator named a number; it wins verbatim
    AUTO = "auto"  # derived from the machine's usable capacity


@dataclass(frozen=True, slots=True)
class ThreadCapacity:
    """How many request worker threads this process runs, and why.

    ``requested`` is what the operator asked for (0 when they asked for
    nothing). ``resolved`` is what the native server actually starts, and is
    the only number a consumer sizing itself against the server may use — the
    two differ on every machine bigger than the auto floor, which is exactly
    where sizing against the request instead of the answer goes wrong.
    """

    requested: int
    resolved: int
    source: ThreadCountSource
    cores: int
    budget: int
    reason: str

    @property
    def pinned(self) -> bool:
        return self.source is ThreadCountSource.PINNED


# ── Database connection pool sizing ──────────────────────────────────────────
#
# Lockstep with the pool's own limits: an explicit size is accepted up to
# POOL_EXPLICIT_MAX (POOL_SIZE's declared maximum in conf.py, and the largest
# value `_db_configure` will honor), and a derived size is never below
# POOL_DERIVED_FLOOR.
POOL_EXPLICIT_MAX = 1024  # largest explicit pool size the native layer accepts
POOL_DERIVED_FLOOR = 32  # derived sizes never go below this
# Headroom above the worker thread count. The only threads that pin a
# connection for life are the request workers (counted above) and the main
# thread; every thread the platform starts — task workers, schedulers, the
# heartbeat, a service's background jobs, every executor thread — is a per-op
# thread (hyperdjango.threadstart) that takes a connection per operation and
# gives it back, so however many of them a process runs they share this
# headroom by turns and never make the pool undersized. Eight is comfortable
# on all deployments and still fits PostgreSQL's default max_connections budget
# when running several HyperDjango processes per host.
POOL_HEADROOM = 8


class PoolSizeSource(StrEnum):
    """Where a resolved pool size came from."""

    EXPLICIT = "explicit"  # a caller passed max_size= to Database
    SETTING = "setting"  # the POOL_SIZE setting named a number
    DERIVED = "derived"  # computed from the resolved worker count


@dataclass(frozen=True, slots=True)
class PoolCapacity:
    """How many connections this process's pool holds, and why.

    ``requested`` is what was asked for (0 when nothing was). ``resolved`` is
    the number handed to the native pool, and is the only number a consumer
    reporting on the pool may use.

    The equation exists because pg.zig pins one connection per worker thread
    for the life of the process (the thread-owned slot fast path): a pool
    smaller than the worker count leaves the excess workers blocked in
    ``pool.acquire`` with nothing that will ever wake them, so the derived size
    is always the resolved worker count plus headroom plus the off-loop
    executor's slots.
    """

    requested: int
    resolved: int
    source: PoolSizeSource
    reason: str

    @property
    def derived(self) -> bool:
        return self.source is PoolSizeSource.DERIVED


def resolve_pool_size(
    threads: ThreadCapacity,
    requested: int | None,
    env_override: int | None,
    offload: int,
) -> PoolCapacity:
    """Resolve the connection pool size — the ONE equation.

    Pure: every input is an argument, so the doctor reporting on the pool and
    the ``Database`` that creates it produce the same number by construction
    rather than by two transcriptions of one formula agreeing. They did not:
    the doctor computed ``min(max(cpu_count * 2, 32), 128)`` and called it the
    native auto-tune, while ``Database`` always passed an explicit size, so on
    any machine where those disagree the doctor reported a pool the process
    did not have.

    ``requested`` is a caller's explicit ``max_size=``; ``env_override`` is the
    ``POOL_SIZE`` setting (Django override or ``HYPER_POOL_SIZE``); ``offload``
    is the size of the DB off-loop executor, whose threads each pin a
    connection while a multiplexing loop's round-trip runs. A value of zero or
    less in either of the first two means "not asked for".
    """
    if requested is not None and requested > 0:
        resolved = min(requested, POOL_EXPLICIT_MAX)
        reason = (
            f"explicit max_size={requested}"
            if resolved == requested
            else f"explicit max_size={requested}, clamped to {POOL_EXPLICIT_MAX}"
        )
        return PoolCapacity(
            requested=requested,
            resolved=resolved,
            source=PoolSizeSource.EXPLICIT,
            reason=reason,
        )
    if env_override is not None and env_override > 0:
        resolved = min(env_override, POOL_EXPLICIT_MAX)
        reason = (
            f"POOL_SIZE={env_override}"
            if resolved == env_override
            else f"POOL_SIZE={env_override}, clamped to {POOL_EXPLICIT_MAX}"
        )
        return PoolCapacity(
            requested=env_override,
            resolved=resolved,
            source=PoolSizeSource.SETTING,
            reason=reason,
        )
    budget = threads.resolved + POOL_HEADROOM + max(offload, 0)
    resolved = max(budget, POOL_DERIVED_FLOOR)
    reason = (
        f"derived from {threads.resolved} worker thread(s) + {POOL_HEADROOM} "
        f"headroom + {max(offload, 0)} off-loop slot(s)"
    )
    if resolved != budget:
        reason += f", raised to the floor of {POOL_DERIVED_FLOOR}"
    return PoolCapacity(
        requested=0,
        resolved=resolved,
        source=PoolSizeSource.DERIVED,
        reason=reason,
    )
