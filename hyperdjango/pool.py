"""
Connection pool operations — health heartbeat.

What lives here runs beside a ``Database``, not inside it, and ``Database``
switches it on from settings:

- ``PoolHeartbeat``: periodic ``SELECT 1`` with latency percentiles and
  consecutive-failure detection. ``Database`` starts one on its own thread
  when ``DB_HEALTHCHECK_ENABLED`` is on, and publishes its verdict as
  ``hyperdjango_db_pool_healthy``.

It is off by default and costs nothing when off — no thread, no metric
series. The persistent slow-query log is ``hyperdjango.slow_queries``: its
table is a model, and this module sits below the model layer.

Usage:
    from hyperdjango.pool import PoolHeartbeat

    db = Database("postgres://localhost/mydb")
    await db.connect()   # starts the heartbeat if settings asked for it

    # or, driving it directly
    heartbeat = PoolHeartbeat(db, interval_seconds=15)
    heartbeat.start_in_thread()
    stats = heartbeat.stats()
    heartbeat.stop()
"""

import asyncio
import threading
import time
from dataclasses import dataclass
from fractions import Fraction

from hyperdjango.logging import logger
from hyperdjango.periodic import PeriodicPass
from hyperdjango.sketch import sample_quantile

# ---------------------------------------------------------------------------
# Pool Heartbeat — background connection health monitoring
# ---------------------------------------------------------------------------

HEARTBEAT_SQL = "SELECT 1"

#: The heartbeat's p99: the nearest rank (hyperdjango.sketch.quantile_rank).
_P99 = Fraction(99, 100)


@dataclass(slots=True, frozen=True)
class HeartbeatStats:
    """Immutable snapshot of heartbeat health metrics."""

    running: bool
    interval_seconds: float
    total_beats: int
    total_failures: int
    consecutive_failures: int
    last_beat_monotonic: float | None
    last_latency_ms: float | None
    avg_latency_ms: float
    min_latency_ms: float
    max_latency_ms: float
    p99_latency_ms: float
    healthy: bool
    uptime_ratio: float


class PoolHeartbeat:
    """Background connection health heartbeat with latency tracking.

    Periodically executes a lightweight query (SELECT 1) against the pool
    to detect dead connections, network partitions, and server restarts.
    Tracks latency percentiles and consecutive failure counts for alerting.

    Usage:
        heartbeat = PoolHeartbeat(db, interval_seconds=15)
        heartbeat.start()

        stats = heartbeat.stats()
        # HeartbeatStats(running=True, healthy=True, avg_latency_ms=0.3, ...)

        heartbeat.stop()

    Telemetry:
        ``Database`` publishes a running heartbeat's verdict and latency as
        ``hyperdjango_db_pool_healthy`` and friends, from a sampler the
        telemetry drain calls once a tick. Nothing here touches metrics — the
        heartbeat measures, the pool that owns it publishes.
    """

    def __init__(
        self,
        db: object,
        interval_seconds: float = 15.0,
        failure_threshold: int = 3,
        latency_window: int = 100,
    ):
        self._db = db
        self._interval = interval_seconds
        self._failure_threshold = failure_threshold
        self._latency_window = latency_window

        # State
        self._total_beats: int = 0
        self._total_failures: int = 0
        self._consecutive_failures: int = 0
        self._last_beat_monotonic: float = 0.0
        self._last_latency_ms: float = 0.0
        self._latencies: list[float] = []
        self._lock = threading.Lock()
        self._task: asyncio.Task | None = None
        # The served process's heartbeat: a periodic pass on a thread of its
        # own (its own loop; started in an EMPTY context -- the probe belongs
        # to no request). The first beat waits one interval, as the task does.
        self._thread = PeriodicPass(
            name="hyperdjango-pool-heartbeat",
            run=self._thread_beat,
            interval_seconds=interval_seconds,
            wait_first=True,
        )
        self._was_healthy = True
        self._running = False
        # Owner token. Guards against a rapid stop()->start() briefly running
        # two heartbeat loops while the cancelled one is still winding down
        # (stop() is sync and cannot await the cancellation settling).
        self._generation: int = 0

    def start(self) -> None:
        """Start the heartbeat as a task on the CURRENT event loop.

        For a process whose loop keeps running — an ASGI server, a test, a
        script that awaits its own work. A process served by the native Zig
        server has no such loop once startup returns, and wants
        :meth:`start_in_thread`.
        """
        if self._running:
            return
        self._running = True
        self._generation += 1
        self._task = asyncio.ensure_future(self._heartbeat_loop(self._generation))
        logger.info(
            "Pool heartbeat started (interval={interval}s, failure_threshold={threshold})",
            interval=self._interval,
            threshold=self._failure_threshold,
        )

    def start_in_thread(self) -> None:
        """Start the heartbeat on its own daemon thread with its own loop.

        This is what a served process uses. Under the native server the event
        loop that ran startup is never driven again — request loops belong to
        the worker threads — so a heartbeat scheduled on it as a task would be
        created, logged as started, and never beat once. A thread beats on its
        own schedule whatever the request path is doing, and its blocking
        round-trip pins exactly one pool connection, which is part of what the
        pool's headroom above the worker count exists for.
        """
        if self._running:
            return
        self._running = True
        self._generation += 1
        self._thread.start()
        logger.info(
            "Pool heartbeat started (interval={interval}s, failure_threshold={threshold})",
            interval=self._interval,
            threshold=self._failure_threshold,
        )

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the heartbeat, whichever way it was started."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self._thread.stop(timeout)
        # Bump the token so a loop still winding down stops owning it.
        self._generation += 1
        logger.info("Pool heartbeat stopped")

    @property
    def running(self) -> bool:
        """Whether a loop or thread is currently beating."""
        return self._running

    async def beat(self) -> bool:
        """Execute a single heartbeat. Returns True if healthy."""
        start = time.perf_counter()
        try:
            result = await self._db.query_val(HEARTBEAT_SQL)
            latency_ms = (time.perf_counter() - start) * 1000
            healthy = result == 1
        # blind-except: heartbeat probe — any query failure means the pool is unhealthy; it is logged and recorded as a failed beat below, and must produce a health verdict rather than propagate.
        except Exception as exc:
            latency_ms = (time.perf_counter() - start) * 1000
            healthy = False
            logger.warning(
                "Heartbeat failed: {error} (latency={latency:.1f}ms)",
                error=str(exc),
                latency=latency_ms,
            )

        with self._lock:
            self._total_beats += 1
            self._last_beat_monotonic = time.monotonic()
            self._last_latency_ms = latency_ms
            self._latencies.append(latency_ms)
            if len(self._latencies) > self._latency_window:
                self._latencies = self._latencies[-self._latency_window :]

            if healthy:
                self._consecutive_failures = 0
            else:
                self._total_failures += 1
                self._consecutive_failures += 1
                if self._consecutive_failures == self._failure_threshold:
                    logger.error(
                        "Pool heartbeat: {n} consecutive failures — pool may be unhealthy",
                        n=self._consecutive_failures,
                    )

        return healthy

    def stats(self) -> HeartbeatStats:
        """Return an immutable snapshot of heartbeat metrics."""
        with self._lock:
            total = self._total_beats
            failures = self._total_failures
            latencies = list(self._latencies)
            return HeartbeatStats(
                running=self._running,
                interval_seconds=self._interval,
                total_beats=total,
                total_failures=failures,
                consecutive_failures=self._consecutive_failures,
                last_beat_monotonic=self._last_beat_monotonic or None,
                last_latency_ms=self._last_latency_ms if total else None,
                avg_latency_ms=sum(latencies) / len(latencies) if latencies else 0.0,
                min_latency_ms=min(latencies) if latencies else 0.0,
                max_latency_ms=max(latencies) if latencies else 0.0,
                p99_latency_ms=sample_quantile(latencies, _P99) or 0.0,
                healthy=self._consecutive_failures < self._failure_threshold,
                uptime_ratio=(total - failures) / total if total else 1.0,
            )

    def get_stats(self) -> dict[str, object]:
        """Dict-based stats for metrics integration."""
        s = self.stats()
        return {
            "healthy": s.healthy,
            "checks": s.total_beats,
            "failures": s.total_failures,
            "last_check_ago_s": round(time.monotonic() - s.last_beat_monotonic, 1)
            if s.last_beat_monotonic
            else None,
            "consecutive_failures": s.consecutive_failures,
            "avg_latency_ms": round(s.avg_latency_ms, 2),
            "p99_latency_ms": round(s.p99_latency_ms, 2),
            "uptime_ratio": round(s.uptime_ratio, 4),
        }

    async def _heartbeat_loop(self, generation: int) -> None:
        """Background loop: beat at interval, log state transitions."""
        was_healthy = True
        while self._running and self._generation == generation:
            try:
                await asyncio.sleep(self._interval)
                if not self._running or self._generation != generation:
                    break
                healthy = await self.beat()
                # Log state transitions
                if was_healthy and not healthy:
                    logger.warning("Pool heartbeat: transitioned to UNHEALTHY")
                elif not was_healthy and healthy:
                    logger.info("Pool heartbeat: recovered to HEALTHY")
                was_healthy = healthy
            except asyncio.CancelledError:
                break
            # blind-except: background heartbeat loop must survive a failed beat; logged and the loop continues (cancellation already breaks above).
            except Exception as exc:
                logger.error("Heartbeat loop error: {error}", error=str(exc))

    async def _thread_beat(self) -> None:
        """One beat of the thread's periodic pass, logging a change of
        verdict (a beat never raises: a failed probe is an unhealthy beat)."""
        healthy = await self.beat()
        if self._was_healthy and not healthy:
            logger.warning("Pool heartbeat: transitioned to UNHEALTHY")
        elif not self._was_healthy and healthy:
            logger.info("Pool heartbeat: recovered to HEALTHY")
        self._was_healthy = healthy
