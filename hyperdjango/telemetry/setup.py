"""
Settings-driven telemetry bootstrap (v0.15.0).

`configure_from_settings()` reads `HYPER_TELEMETRY_*` env vars (via
`conf.get_setting`) and returns a fully wired `TelemetryMiddleware`
ready to `app.use()`. It also registers the middleware's shutdown
hook on `app` so the background drain thread is stopped cleanly on
`SIGTERM` / `hyper stop`.

Typical app-side usage:

    from hyperdjango import HyperApp
    from hyperdjango.telemetry import configure_from_settings

    app = HyperApp()
    telemetry = configure_from_settings(app)
    if telemetry is not None and telemetry.prometheus_sink is not None:
        app.mount_metrics(telemetry.prometheus_sink.handler)  # the one /metrics

Environment / settings surface:

    HYPER_TELEMETRY_ENABLED=1              # master switch
    HYPER_TELEMETRY_SERVICE_NAME=myapp     # default tracer name
    HYPER_TELEMETRY_SAMPLE_RATIO=0.1       # head sampling rate
    HYPER_TELEMETRY_DRAIN_INTERVAL_SECONDS=0.5     # seconds
    HYPER_TELEMETRY_EXTRACT_TRACEPARENT=1  # honor inbound W3C
    HYPER_TELEMETRY_SINKS=prometheus,stdout  # comma-separated

When `TELEMETRY_ENABLED` is False (the default), this function
returns None and never imports any sink. It's safe to call
unconditionally at app startup — there is zero cost when telemetry
is off.

Return value: an opaque `TelemetryBootstrap` dataclass holding the
middleware + the attached sinks. The `prometheus_sink` attribute is
None when the Prometheus sink wasn't enabled; the `spans_sink` lookup
returns the first non-Prometheus sink (or None).
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from hyperdjango._hyperdjango_native import (
    _span_capacity,
    _span_configure,
    _span_is_operational,
)
from hyperdjango.conf import DEFAULTS, get_setting, validate_span_ring_capacity
from hyperdjango.logging import logger, register_request_log_observer
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.health import BootstrapRecord, _bootstraps
from hyperdjango.telemetry.middleware import TelemetryMiddleware
from hyperdjango.telemetry.sampling import ParentBased, RatioSample
from hyperdjango.telemetry.sinks.base import TelemetrySink
from hyperdjango.telemetry.sinks.memory import InMemorySink
from hyperdjango.telemetry.sinks.otlp import OTLPSpanSink
from hyperdjango.telemetry.sinks.prometheus import PrometheusSink
from hyperdjango.telemetry.sinks.stdout import StdoutSink
from hyperdjango.telemetry.tracing import Tracer, auto_log_correlation_patcher

if TYPE_CHECKING:
    from hyperdjango.app import HyperApp


#: Whether this process logs its requests, published as a metric so the answer
#: is readable from a scrape rather than only from the source of the app that
#: built the middleware stack.
#:
#: The logging package cannot register this itself: telemetry imports logging
#: during its own bootstrap, so the dependency runs one way only. The package
#: owns the fact and this subscribes to it.
_request_log_configured = _tel_metrics.Gauge(
    "hyperdjango_request_log_configured",
    "1 when this process installed a request logger. 0 means no per-request "
    "record exists at all, so after an incident nothing ties a user, a path "
    "and a status together — only aggregate rates survive.",
)


def _observe_request_log(installed: bool) -> None:
    """Publish request-logger presence as a gauge."""
    _request_log_configured.set(1 if installed else 0)


@dataclass(slots=True)
class TelemetryBootstrap:
    """Result of a successful `configure_from_settings()` call.

    Fields:
      middleware:     The `TelemetryMiddleware` — pass to `app.use()`.
      prometheus_sink: The `PrometheusSink` instance if enabled, else
                      None. Mount its handler at `/metrics`.
      sinks:          Ordered list of all attached sinks (for tests).
    """

    middleware: TelemetryMiddleware
    sinks: list[TelemetrySink]
    prometheus_sink: PrometheusSink | None = None
    stdout_sink: StdoutSink | None = None
    memory_sink: InMemorySink | None = None


# ── Sink factory ────────────────────────────────────────────────────────────


def _build_sinks(
    names: list[str],
) -> tuple[
    list[TelemetrySink],
    PrometheusSink | None,
    StdoutSink | None,
    InMemorySink | None,
]:
    """Instantiate sinks from their short names.

    Duplicate names are collapsed — each sink type is created at
    most once per boot.
    """
    prom: PrometheusSink | None = None
    stdout: StdoutSink | None = None
    memory: InMemorySink | None = None
    seen: set[str] = set()
    sinks: list[TelemetrySink] = []
    for raw in names:
        name = raw.strip().lower()
        if not name or name in seen:
            continue
        seen.add(name)
        if name == "prometheus":
            prom = PrometheusSink()
            sinks.append(prom)
        elif name == "stdout":
            stdout = StdoutSink()
            sinks.append(stdout)
        elif name == "memory":
            memory = InMemorySink()
            sinks.append(memory)
        elif name == "otlp":
            sinks.append(OTLPSpanSink.from_settings())
        else:
            raise ValueError(
                f"Unknown telemetry sink {name!r}. "
                f"Valid: prometheus, stdout, memory, otlp. "
                f"For custom sinks, instantiate TelemetryMiddleware directly."
            )
    return sinks, prom, stdout, memory


# ── Public bootstrap ────────────────────────────────────────────────────────


def configure_from_settings(
    app: HyperApp | None = None, *, debug_defaults: bool = False
) -> TelemetryBootstrap | None:
    """Build a `TelemetryMiddleware` from `HYPER_TELEMETRY_*` settings.

    `debug_defaults=True`: an `app` served in DEBUG gets the development
    defaults — telemetry on, every request sampled. They are written to the
    DEFAULTS tier, so an operator's `TELEMETRY_ENABLED` /
    `TELEMETRY_SAMPLE_RATIO` (Django settings, `HYPER_*` env, `.env`) still
    wins; in production (DEBUG off) nothing changes.

    Returns None when `TELEMETRY_ENABLED` is False — the caller can
    short-circuit without any further wiring.

    If `app` is passed, the middleware is registered automatically
    via `app.use(middleware)` and `app.on_shutdown(middleware.shutdown, after_task_drain=True)`.
    Otherwise the caller is responsible for wiring both.

    Example:

        telemetry = configure_from_settings(app)
        if telemetry is not None and telemetry.prometheus_sink is not None:
            app.mount_metrics(telemetry.prometheus_sink.handler)
    """
    if debug_defaults and app is not None and app.debug:
        DEFAULTS["TELEMETRY_ENABLED"] = True
        DEFAULTS["TELEMETRY_SAMPLE_RATIO"] = 1.0
    if not get_setting("TELEMETRY_ENABLED"):
        return None

    # One bootstrap per app. A second call used to wire a second middleware, a
    # second drain thread and a second shutdown hook onto the same app: every
    # HTTP metric double-counted, two threads draining one ring into two sink
    # sets, and a shutdown that stopped only one of them — while the second
    # caller held a `prometheus_sink` that was not the one serving the app's
    # `/metrics`. Hand back the wiring that already exists instead.
    if app is not None:
        existing = _bootstraps.get(app)
        if existing is not None:
            logger.warning(
                "telemetry: this app is already configured as {name}; "
                "returning the existing bootstrap rather than starting a "
                "second middleware, drain thread and shutdown hook.",
                name=existing.service_name,
            )
            return existing.bootstrap

    service_name = get_setting("TELEMETRY_SERVICE_NAME")
    sample_ratio = get_setting("TELEMETRY_SAMPLE_RATIO")
    drain_interval = get_setting("TELEMETRY_DRAIN_INTERVAL_SECONDS")
    extract_traceparent = get_setting("TELEMETRY_EXTRACT_TRACEPARENT")
    sink_names = get_setting("TELEMETRY_SINKS") or []
    span_ring_capacity = int(get_setting("TELEMETRY_SPAN_RING_CAPACITY"))

    # Judge the capacity with the platform's one statement of the ring's rule,
    # before the FFI call rather than after it. The native layer refuses the
    # same values; asking first is what lets `hyper doctor` predict this
    # refusal from the same function, instead of grading the capacity by its
    # own arithmetic and certifying one the server cannot start with.
    validate_span_ring_capacity(span_ring_capacity)

    # Configure the native ring BEFORE the first span is recorded.
    #
    # `_span_configure` semantics:
    #   - ValueError: bad capacity (not power of 2, or out of range)
    #     → fatal, re-raise (the user's setting is broken; better to
    #     fail loud at boot than silently fall back to a default).
    #   - RuntimeError: ring is already operational at a different
    #     capacity (live span recording in progress) → log + ignore;
    #     reconfiguration of a live ring would dangle in-flight
    #     handles. Common in tests that call configure_from_settings
    #     more than once.
    #
    # Skip the call entirely if the requested capacity matches the
    # current configured/live value — saves one FFI call and one log
    # line in the common case where everything is already aligned.
    if span_ring_capacity != _span_capacity():
        try:
            _span_configure(span_ring_capacity)
        except RuntimeError as exc:
            # Distinguish "ring is live and serving" (the safe case)
            # from "init failed and we can't recover" (alarming).
            if _span_is_operational():
                logger.warning(
                    "telemetry: span ring already operational at {live} "
                    "slots; requested {wanted} ignored (live reconfig "
                    "would dangle in-flight handles): {err}",
                    live=_span_capacity(),
                    wanted=span_ring_capacity,
                    err=exc,
                )
            else:
                logger.error(
                    "telemetry: span ring init previously failed; "
                    "configure({wanted}) raised {err}. Telemetry will "
                    "drop every span until init succeeds.",
                    wanted=span_ring_capacity,
                    err=exc,
                )
        except ValueError as exc:
            logger.error(
                "telemetry: invalid TELEMETRY_SPAN_RING_CAPACITY {wanted}: "
                "{err}. Must be a power of 2 in [256, 16777216].",
                wanted=span_ring_capacity,
                err=exc,
            )
            raise

    tracer = Tracer(
        name=str(service_name),
        sampler=ParentBased(root=RatioSample(float(sample_ratio))),
    )
    sinks, prom, stdout, memory = _build_sinks(list(sink_names))
    middleware = TelemetryMiddleware(
        tracer=tracer,
        sinks=sinks,
        drain_interval_seconds=float(drain_interval),
        extract_traceparent=bool(extract_traceparent),
    )

    # Global enable — single source of truth for the fast-path flag.
    _tel_metrics.enable()

    # Subscribe to request-logger presence. Registration invokes the observer
    # once with the current state, so it does not matter whether the access-log
    # middleware was built before or after this call — and a later one still
    # moves the gauge. Registering after `enable()` because the gauge is a
    # no-op before it.
    register_request_log_observer(_observe_request_log)

    # Auto-correlate every log record with the active span (v0.15.1).
    # Must run AFTER `enable()` so the patcher's `current()` lookup
    # sees a real ContextVar — and BEFORE `app.use(middleware)` so
    # any logs emitted from middleware setup are correlated. Skipped
    # when the user opts out via TELEMETRY_AUTO_LOG_CORRELATION=False.
    #
    # We compose with any existing core.patcher so the user's own
    # patcher (if any) still runs. Order: user patcher first, then
    # the trace correlator — that way the user can mutate the record
    # however they like and we still inject trace_id last (last write
    # wins for any contested keys, but `auto_log_correlation_patcher`
    # is in-place merge with first-write-wins so it never overwrites
    # the user's choice).
    auto_correlate = bool(get_setting("TELEMETRY_AUTO_LOG_CORRELATION"))
    if auto_correlate:
        existing = logger._core.patcher
        if existing is None:
            logger._core.patcher = auto_log_correlation_patcher
        elif existing is not auto_log_correlation_patcher:
            # Chain the existing user patcher and our injector. The
            # user's patcher runs first so the trace context is
            # always the LAST mutation — guarantees consistent
            # ordering regardless of the user's patcher behavior.
            user_patcher = existing

            def _chained_patcher(record: dict) -> None:
                user_patcher(record)
                auto_log_correlation_patcher(record)

            logger._core.patcher = _chained_patcher

    bootstrap = TelemetryBootstrap(
        middleware=middleware,
        sinks=sinks,
        prometheus_sink=prom,
        stdout_sink=stdout,
        memory_sink=memory,
    )

    if app is not None:
        app.use(middleware)
        app.on_shutdown(middleware.shutdown, after_task_drain=True)
        # Recorded only for an app — `configure_from_settings(None)` wires
        # nothing, so its caller owns the result and may legitimately build
        # more than one.
        _bootstraps.put(app, BootstrapRecord(str(service_name), bootstrap))

    return bootstrap
