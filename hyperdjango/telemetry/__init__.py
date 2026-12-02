"""
HyperDjango telemetry — native metrics + span recording (v0.15.0+).

This package is the public entry point for the unified telemetry
system. It sits on top of the runtime-dynamic metric registry shipped
in v0.14.19 (`zig/src/metrics_py.zig`) and the span ring buffer
landing in Phase 3.

Disabled by default. Apps opt in via:

    # 1. Env var (simplest for prod)
    HYPER_TELEMETRY_ENABLED=1

    # 2. Settings
    TELEMETRY = {"enabled": True, "service_name": "myapp"}

    # 3. Programmatic (services, tests)
    from hyperdjango.telemetry import enable
    enable()

When disabled (the default), every public method of every metric and
span class is a single-branch no-op — see the `_enabled` flag gate
in each class. This matches the zero-cost-when-disabled pattern
already used by `hyperdjango/database.py` for query tracking.

No protobuf. No OTLP SDK dependency. Span export is JSON via
`StdoutSink` / `InMemorySink`, or via user-provided sinks that
implement the `TelemetrySink` Protocol (any OTLP-compatible
backend or custom HTTP exporter).

Phase 2 exports (metrics facade only):

    from hyperdjango.telemetry import (
        Counter, CounterVec,
        Gauge, GaugeVec,
        Histogram, HistogramVec,
        TelemetrySink,
        PrometheusSink,
        enable, disable, is_enabled,
    )

Phase 3 adds: Tracer, Span, SpanContext, sampling.*
Phase 4 adds: TelemetryMiddleware, StdoutSink, InMemorySink, w3c.*
"""

from hyperdjango.telemetry.assertions import TelemetryAssertions
from hyperdjango.telemetry.carry import carried, continue_in
from hyperdjango.telemetry.collectors import (
    Collector,
    MetricFamily,
    Sample,
    register_collector,
    unregister_collector,
)
from hyperdjango.telemetry.context import SpanContext, current
from hyperdjango.telemetry.health import DrainHealth, DrainStatus, drain_status
from hyperdjango.telemetry.metrics import (
    Counter,
    CounterVec,
    Gauge,
    GaugeVec,
    Histogram,
    HistogramVec,
    disable,
    enable,
    is_enabled,
    register_sampler,
)
from hyperdjango.telemetry.middleware import TelemetryMiddleware
from hyperdjango.telemetry.sampling import (
    AlwaysSample,
    NeverSample,
    ParentBased,
    RatioSample,
    SamplingPolicy,
)
from hyperdjango.telemetry.scrape import (
    SCRAPE_SCHEME,
    admits_scrape,
    mount_metrics,
    presents_scrape_token,
    scrape_authorization,
    scrape_token,
)
from hyperdjango.telemetry.setup import (
    TelemetryBootstrap,
    configure_from_settings,
)
from hyperdjango.telemetry.sinks.base import TelemetrySink
from hyperdjango.telemetry.sinks.memory import InMemorySink
from hyperdjango.telemetry.sinks.prometheus import PrometheusSink
from hyperdjango.telemetry.sinks.stdout import StdoutSink
from hyperdjango.telemetry.tracing import (
    NO_TENANT_LABEL,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_UNSET,
    ActiveTenant,
    NoopSpan,
    Span,
    Tracer,
    active_tenant,
    auto_log_correlation_patcher,
    bind_trace_context,
    current_span,
    note_active_tenant,
)
from hyperdjango.telemetry.w3c import (
    format_traceparent,
    format_tracestate,
    parse_traceparent,
    parse_tracestate,
)

__all__ = [
    "carried",
    "continue_in",
    "NO_TENANT_LABEL",
    "SCRAPE_SCHEME",
    "STATUS_ERROR",
    "STATUS_OK",
    "STATUS_UNSET",
    "ActiveTenant",
    "AlwaysSample",
    "Counter",
    "CounterVec",
    "DrainHealth",
    "DrainStatus",
    "Gauge",
    "GaugeVec",
    "Histogram",
    "HistogramVec",
    "InMemorySink",
    "NeverSample",
    "NoopSpan",
    "ParentBased",
    "PrometheusSink",
    "RatioSample",
    "SamplingPolicy",
    "Span",
    "SpanContext",
    "StdoutSink",
    "TelemetryAssertions",
    "TelemetryBootstrap",
    "TelemetryMiddleware",
    "TelemetrySink",
    "Tracer",
    "active_tenant",
    "auto_log_correlation_patcher",
    "configure_from_settings",
    "bind_trace_context",
    "current",
    "current_span",
    "disable",
    "drain_status",
    "enable",
    "format_traceparent",
    "format_tracestate",
    "is_enabled",
    "admits_scrape",
    "mount_metrics",
    "presents_scrape_token",
    "note_active_tenant",
    "parse_traceparent",
    "parse_tracestate",
    "register_sampler",
    "Collector",
    "MetricFamily",
    "Sample",
    "register_collector",
    "unregister_collector",
    "scrape_authorization",
    "scrape_token",
]
