"""
Telemetry self-observability — is the exporter itself alive and lossless?

Every other series in the platform is conditional on two things an operator
could not previously see: a background drain thread that nobody watches, and a
fixed-size span ring that drops silently when it overflows.

  * **A dead drain worker serves a frozen 200.** ``PrometheusSink.handler``
    returns bytes that only the drain thread refreshes. When that thread dies
    the scrape keeps answering 200 with the last good exposition forever, and
    flat counters read as "no traffic" rather than "no exporter" — the one
    answer a scraper cannot act on. The series here make the difference
    visible (``hyperdjango_telemetry_drain_age_seconds`` climbs, workers_live
    drops to 0) and :func:`drain_status` lets the scrape answer 503 instead.

  * **A full span ring loses traces in silence.** The native ring returns the
    sentinel handle both for a span the sampler declined and for one it had no
    slot for, and the single native counter conflates them. Only the Python
    side knows which is which: it made the sampling decision. A span that was
    sampled and still came back with handle 0 is lost data, and it is counted
    here as ``reason="ring_full"``. Unsampled spans are deliberately NOT
    counted — they are policy, not loss, and counting them would put an FFI
    call on the unsampled path, which is the production hot path.

The age gauge is pushed by :func:`sample_drain_health`, registered with the
telemetry sampler registry. The drain worker runs it once per tick; the scrape
path runs it again whenever it has to recompute, so a dead worker's age keeps
climbing in the served exposition instead of freezing with everything else.
"""

import sys
import threading
import weakref
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import _span_capacity
from hyperdjango.clock import unix_time
from hyperdjango.conf import get_setting
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.sinks.base import TelemetrySink
from hyperdjango.timedeltas import naturaldelta

# ── Series ──────────────────────────────────────────────────────────────────
#
# Help strings name the incident each series detects, in the style the native
# server's registrations use: a dashboard panel should be readable at 03:00 by
# someone who has never read this file.

_drain_ticks_total = _tel_metrics.Counter(
    "hyperdjango_telemetry_drain_ticks_total",
    "Completed telemetry drain cycles. A flat rate with live traffic means "
    "the exporter stopped, not that the traffic did.",
)
_last_drain_unixtime = _tel_metrics.Gauge(
    "hyperdjango_telemetry_last_drain_unixtime",
    "Wall-clock time of the last completed drain. "
    "time() - this > a few drain intervals means the exporter is stalled.",
)
_drain_age_seconds = _tel_metrics.Gauge(
    "hyperdjango_telemetry_drain_age_seconds",
    "Seconds since the last completed drain, recomputed at scrape time so a "
    "dead drain thread makes this climb instead of freezing.",
)
_drain_workers_total = _tel_metrics.Gauge(
    "hyperdjango_telemetry_drain_workers_total",
    "Telemetry drain workers started and not yet shut down.",
)
_drain_workers_live = _tel_metrics.Gauge(
    "hyperdjango_telemetry_drain_workers_live",
    "Telemetry drain worker threads still alive. Below workers_total means a "
    "drain thread died and its sinks are receiving nothing.",
)
_sink_errors_total = _tel_metrics.CounterVec(
    "hyperdjango_telemetry_sink_errors_total",
    "Telemetry drain/sink/sampler failures by sink type and operation. These "
    "are isolated so one broken sink cannot starve the others — which is "
    "exactly why they need a counter to be noticed at all.",
    label_names=("sink", "op"),
)
_spans_dropped_total = _tel_metrics.CounterVec(
    "hyperdjango_telemetry_spans_dropped_total",
    "Spans that were sampled for recording and then lost. reason=ring_full "
    "means the span ring had no free slot: raise "
    "TELEMETRY_SPAN_RING_CAPACITY or shorten TELEMETRY_DRAIN_INTERVAL_SECONDS.",
    label_names=("reason",),
)
_span_ring_capacity = _tel_metrics.Gauge(
    "hyperdjango_telemetry_span_ring_capacity",
    "Configured span-ring slot count, so spans_dropped_total can be read "
    "against the headroom that produced it.",
)

#: The single label value for a span that was sampled and then had nowhere to
#: go. Kept as a constant so the bump site cannot drift from the help string.
DROP_REASON_RING_FULL: str = "ring_full"


# ── Drain liveness ──────────────────────────────────────────────────────────


@dataclass(slots=True, eq=False)
class DrainHealth:
    """Liveness of one drain worker, readable from any thread.

    Owned by the worker; read by the sampler and by the scrape handler. Every
    field is a single word-sized store, so no lock is needed: a reader sees
    either the previous value or the new one.

    ``eq=False`` is load-bearing: the registry holds these in a list and
    removes by value, and two workers started in the same tick with the same
    interval would otherwise compare equal, so deregistering one would drop
    the other's record and leave a dead worker invisible.
    """

    interval_seconds: float
    last_drain_unixtime: float = 0.0
    ticks: int = 0
    started: bool = False
    stopped: bool = False
    thread: threading.Thread | None = None

    def mark_started(self, thread: threading.Thread) -> None:
        """Record the worker thread and start the staleness clock.

        The clock starts at start() rather than at the first tick so a worker
        that dies before ever draining still ages out.
        """
        self.thread = thread
        self.started = True
        self.last_drain_unixtime = unix_time()

    def mark_drained(self) -> None:
        self.ticks += 1
        self.last_drain_unixtime = unix_time()

    def mark_stopped(self) -> None:
        self.stopped = True

    def is_alive(self) -> bool:
        thread = self.thread
        return thread is not None and thread.is_alive()

    def age_seconds(self, now: float) -> float:
        if self.last_drain_unixtime <= 0.0:
            return 0.0
        age = now - self.last_drain_unixtime
        return max(0.0, age)


@dataclass(frozen=True, slots=True)
class DrainStatus:
    """What the scrape path needs to decide how to answer.

    ``stale`` is the load-bearing field: it is True only when a worker that
    was started and not shut down has either died or gone longer than
    ``TELEMETRY_DRAIN_STALE_INTERVALS`` drain intervals without completing a
    cycle. A deployment with no drain worker at all (the sink mounted
    directly, which is a supported wiring) is never stale.
    """

    workers_total: int = 0
    workers_live: int = 0
    age_seconds: float = 0.0
    stale: bool = False
    reason: str = ""


_registry: list[DrainHealth] = []
_registry_lock = threading.Lock()


def register_drain(health: DrainHealth) -> None:
    """Register a drain worker's liveness record for sampling and scraping."""
    with _registry_lock:
        if health not in _registry:
            _registry.append(health)


def unregister_drain(health: DrainHealth) -> None:
    """Drop a worker's record — called on shutdown so a cleanly-stopped
    exporter never makes the scrape answer 503."""
    with _registry_lock:
        if health in _registry:
            _registry.remove(health)


def _stale_after(interval: float) -> float:
    intervals = float(get_setting("TELEMETRY_DRAIN_STALE_INTERVALS"))
    return interval * intervals


def drain_status(now: float | None = None) -> DrainStatus:
    """Aggregate every registered worker into one answer for the scrape path.

    Reads the registry under its lock and does no I/O, so it is safe to call
    on the scrape path.
    """
    stamp = unix_time() if now is None else now
    with _registry_lock:
        workers = list(_registry)
    total = 0
    alive = 0
    worst_age = 0.0
    stale = False
    reason = ""
    for health in workers:
        if health.stopped or not health.started:
            continue
        total += 1
        age = health.age_seconds(stamp)
        if age > worst_age:
            worst_age = age
        if health.is_alive():
            alive += 1
            if age > _stale_after(health.interval_seconds):
                stale = True
                reason = (
                    f"drain worker alive but last completed cycle was "
                    f"{naturaldelta(age)} ago (interval {naturaldelta(health.interval_seconds)})"
                )
        else:
            stale = True
            reason = (
                f"drain worker thread is dead; last completed cycle was "
                f"{naturaldelta(age)} ago (interval {naturaldelta(health.interval_seconds)})"
            )
    return DrainStatus(
        workers_total=total,
        workers_live=alive,
        age_seconds=worst_age,
        stale=stale,
        reason=reason,
    )


def sample_drain_health() -> None:
    """Sampler — push drain liveness and ring capacity into the registry.

    Registered with the telemetry sampler registry below, so the drain worker
    runs it once per tick. The scrape path runs it again when it recomputes,
    which is what makes the age gauge climb while the worker is dead instead
    of freezing at the value the worker last wrote.
    """
    status = drain_status()
    _drain_workers_total.set(status.workers_total)
    _drain_workers_live.set(status.workers_live)
    _drain_age_seconds.set(int(status.age_seconds))
    latest = 0.0
    with _registry_lock:
        for health in _registry:
            if health.last_drain_unixtime > latest:
                latest = health.last_drain_unixtime
    _last_drain_unixtime.set(int(latest))
    _span_ring_capacity.set(int(_span_capacity()))


_tel_metrics.register_sampler(sample_drain_health)


def note_drain_tick(health: DrainHealth) -> None:
    """Record one completed drain cycle. Called at the END of the cycle so the
    timestamp means "a full drain finished", not "a drain was attempted"."""
    health.mark_drained()
    _drain_ticks_total.inc()


def note_span_dropped(reason: str) -> None:
    """Count a span that was sampled for recording and then lost."""
    _spans_dropped_total.inc_tuple((reason,))


def _print_sink_error(op: str, sink: TelemetrySink | None, exc: BaseException) -> None:
    """Count and report a drain/sink/sampler failure.

    Uses plain ``print(..., flush=True)`` rather than the framework logger to
    avoid a reentrant loop if the logger itself is instrumented with
    telemetry. The counter is what makes a failure that repeats every tick
    visible without anyone reading stderr; it is bumped BEFORE the write so a
    failing stderr cannot also lose the count.
    """
    name = type(sink).__name__ if sink is not None else "telemetry"
    _sink_errors_total.inc_tuple((name, op))
    print(
        f"[hyper-telemetry] {name}.{op} raised {type(exc).__name__}: {exc}",
        file=sys.stderr,
        flush=True,
    )


# ── Scrape-path decision ────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ScrapeDecision:
    """How ``PrometheusSink.handler`` should answer this scrape."""

    status: DrainStatus
    recompute: bool
    http_status: int
    note: bytes = b""


def scrape_decision(cache_age_seconds: float, have_cache: bool) -> ScrapeDecision:
    """Decide whether to serve the cached exposition, and with what status.

    Two rules, both from the same premise — the scrape must never report
    something the process does not currently believe:

    * Serving bytes older than two drain intervals is serving a claim about a
      moment that has passed, so recompute instead. The fallback path already
      existed for cold start; this extends it to a stalled exporter.
    * If the exporter is stale, answer 503. A frozen 200 is indistinguishable
      from a healthy process with no traffic, which is precisely the failure
      an operator cannot act on; a 503 sets ``up == 0`` and fires the
      scrape-failure alert every Prometheus deployment already has.
    """
    status = drain_status()
    fields: list[float] = []
    with _registry_lock:
        for health in _registry:
            if health.started and not health.stopped:
                fields.append(health.interval_seconds)
    interval = min(fields) if fields else 0.0
    recompute = (not have_cache) or status.stale
    if interval > 0.0 and cache_age_seconds > 2.0 * interval:
        recompute = True
    note = b""
    if status.stale:
        note = (
            b"# hyperdjango: telemetry exporter is stale -- "
            + status.reason.encode("utf-8", "replace")
            + b"\n"
        )
    return ScrapeDecision(
        status=status,
        recompute=recompute,
        http_status=503 if status.stale else 200,
        note=note,
    )


# ── Bootstrap re-entry guard ────────────────────────────────────────────────
#
# `configure_from_settings(app)` wires a middleware, a drain thread and a
# shutdown hook onto an app. Called twice on the same app it wired all three
# twice: two threads draining the same ring into two sink sets, double-counted
# HTTP metrics, and a shutdown that stopped one of the two. Nothing in the
# result said which bootstrap an object belonged to, so the second caller's
# `prometheus_sink` was not the one serving the app's `/metrics`.
#
# The guard is keyed by app identity, held weakly so a discarded app does not
# pin its middleware. Apps that opt out of weak references (or callers that
# pass no app at all) fall back to owning their own wiring, which is the
# documented contract for `configure_from_settings(None)`.


@dataclass(frozen=True, slots=True)
class BootstrapRecord:
    """An existing bootstrap, and the service name it was built under.

    The name is what the refusal message reports: "this app already has
    telemetry configured as <name>" tells the second caller which wiring won,
    which is the question that matters when two call sites disagree.
    """

    service_name: str
    bootstrap: object


@dataclass(slots=True)
class _BootstrapRegistry:
    """Per-app record of an existing telemetry bootstrap.

    Keyed weakly by app identity — never by ``id()``, which CPython reuses
    after a collection, so a fresh app could inherit a dead one's middleware.
    """

    by_app: weakref.WeakKeyDictionary = field(default_factory=weakref.WeakKeyDictionary)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, app: object) -> BootstrapRecord | None:
        with self.lock:
            return self.by_app.get(app)

    def put(self, app: object, record: BootstrapRecord) -> None:
        with self.lock:
            self.by_app[app] = record

    def clear(self) -> None:
        with self.lock:
            self.by_app.clear()


_bootstraps = _BootstrapRegistry()
