"""Doctor checks: can this deployment be operated once it is running?

Every other category asks whether the platform will work. This one asks
whether anyone will be able to see it working. Before it existed, a service
could pass `hyper doctor` green with telemetry enabled and no sink, telemetry
enabled and nothing serving the scrape, a span ring sized for one-percent
sampling while the ratio was set to one, no audit log at all, and the stdlib
logging bridge switched off — and the first production incident was also the
first discovery that nothing had been collected.

Two of these checks read a running server rather than a settings file,
because that is the only place the answer lives: whether a route serves the
scrape, and whether the process installed an audit log, are facts about the
process, not about its configuration. When nothing is listening they report
SKIP with the reason, so an offline `hyper doctor` stays useful and never
invents a verdict it could not reach.
"""

import os

from hyperdjango._hyperdjango_native import _ws_active_count
from hyperdjango.app import resolve_ws_max_connections
from hyperdjango.conf import (
    SPAN_RING_MAX_CAPACITY,
    SPAN_RING_MIN_CAPACITY,
    get_setting,
    resolve_thread_count,
    validate_span_ring_capacity,
)
from hyperdjango.doctor._checks_build import read_native_config
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.doctor._scrape import ensure_scrape, no_scrape_reason, series_value
from hyperdjango.telemetry.scrape import scrape_token

#: Requests per second one worker thread is assumed to serve when sizing the
#: span ring — a 10 ms request. A floor, not a prediction: the point is to
#: catch a ring that cannot hold one drain interval of spans even under this
#: modest assumption.
_REQUESTS_PER_THREAD_PER_SECOND = 100

#: Headroom over the computed per-interval span count, so a ring that is
#: exactly big enough on paper is still flagged.
_RING_HEADROOM = 1.5

_SECURITY_LOG_SERIES = "hyperdjango_security_log_configured"

_REQUEST_LOG_SERIES = "hyperdjango_request_log_configured"

#: Fraction of the WebSocket admission cap at which the doctor starts warning.
_WS_ADMISSION_WARN_RATIO = 0.9


@doctor_check("observability", "telemetry_enabled", order=10)
def check_telemetry_enabled(ctx: DoctorContext) -> list[CheckResult]:
    """Is telemetry on, and is it on for BOTH halves of the platform?

    The native server keeps counters of its own, and the switch used to reach
    only the Python facade — so "is telemetry on" had two answers and the
    doctor reported the one that governed the fewer signals. It reads both now:
    the setting says what was asked for, the native snapshot says what the
    running server resolved. They disagree when a server started before the
    setting changed, which is exactly the case where a scrape carries series
    from two epochs.
    """
    enabled = bool(get_setting("TELEMETRY_ENABLED"))
    native = read_native_config()
    if not enabled:
        return [
            CheckResult(
                name="telemetry_enabled",
                category="observability",
                status=CheckStatus.WARN,
                message="Telemetry is disabled — no metrics, no spans",
                detail=(
                    "Nothing is collected: no request rates, no latency "
                    "histogram, no pool saturation, no refusal counters."
                ),
                hint="Set HYPER_TELEMETRY_ENABLED=1 (or TELEMETRY_ENABLED in settings)",
            )
        ]
    if native.resolved and not native.telemetry_enabled:
        return [
            CheckResult(
                name="telemetry_enabled",
                category="observability",
                status=CheckStatus.WARN,
                message="Telemetry is on in settings but off in the running server",
                detail=(
                    "The native server resolved its telemetry gate before this "
                    "setting reached it, so the native response counters are not "
                    "registered and the scrape carries only the Python series."
                ),
                hint="Set TELEMETRY_ENABLED before the server starts, then restart it",
            )
        ]
    return [
        CheckResult(
            name="telemetry_enabled",
            category="observability",
            status=CheckStatus.PASS,
            message="Telemetry enabled",
            metric_value=str(get_setting("TELEMETRY_SERVICE_NAME")),
        )
    ]


@doctor_check("observability", "telemetry_sink", order=20)
def check_telemetry_sink(ctx: DoctorContext) -> list[CheckResult]:
    """With telemetry on, whether any sink receives it (TELEMETRY_SINKS). FAIL
    when none does: spans and metrics are built and thrown away."""
    if not get_setting("TELEMETRY_ENABLED"):
        return [
            CheckResult(
                name="telemetry_sink",
                category="observability",
                status=CheckStatus.SKIP,
                message="Telemetry disabled — no sink to check",
            )
        ]
    sinks = list(get_setting("TELEMETRY_SINKS") or [])
    if not sinks:
        return [
            CheckResult(
                name="telemetry_sink",
                category="observability",
                status=CheckStatus.FAIL,
                message="Telemetry is enabled with no sink configured",
                detail=(
                    "Spans are drained from the ring and dropped, and the "
                    "exposition is built and discarded: the cost is paid and "
                    "nothing leaves the process."
                ),
                hint="Set TELEMETRY_SINKS, e.g. HYPER_TELEMETRY_SINKS=prometheus",
            )
        ]
    return [
        CheckResult(
            name="telemetry_sink",
            category="observability",
            status=CheckStatus.PASS,
            message=f"Telemetry sinks: {', '.join(str(s) for s in sinks)}",
        )
    ]


@doctor_check("observability", "metrics_endpoint", order=30)
def check_metrics_endpoint(ctx: DoctorContext) -> list[CheckResult]:
    """Ask a running server for its scrape, and keep the body for later checks."""
    if not get_setting("TELEMETRY_ENABLED"):
        return [
            CheckResult(
                name="metrics_endpoint",
                category="observability",
                status=CheckStatus.SKIP,
                message="Telemetry disabled — nothing to scrape",
            )
        ]
    ensure_scrape(ctx)
    status = ctx.metrics_status
    if ctx.metrics_unanswered:
        return [
            CheckResult(
                name="metrics_endpoint",
                category="observability",
                status=CheckStatus.WARN,
                message="The server is too slow to scrape",
                detail=ctx.metrics_unanswered,
                hint=(
                    "A scraper with a shorter timeout gets nothing from this "
                    "server: check its load and the size of its exposition"
                ),
            )
        ]
    if status == 0:
        return [
            CheckResult(
                name="metrics_endpoint",
                category="observability",
                status=CheckStatus.SKIP,
                message="No server listening — cannot check the scrape",
                hint=(
                    "Start the server (hyper start) and re-run to verify "
                    "/metrics is mounted and the exporter is alive"
                ),
            )
        ]
    body = ctx.metrics_text
    if status == 200:
        return [
            CheckResult(
                name="metrics_endpoint",
                category="observability",
                status=CheckStatus.PASS,
                message="/metrics is served and the exporter is current",
                metric_value=f"{len(body.splitlines())} lines",
            )
        ]
    if status == 503:
        return [
            CheckResult(
                name="metrics_endpoint",
                category="observability",
                status=CheckStatus.FAIL,
                message="/metrics reports the telemetry exporter as stale",
                detail=(
                    "The drain worker has not completed a cycle in several "
                    "intervals, so every exported series is frozen. "
                    + ctx.metrics_status_line
                ),
                hint="Check the server log for [hyper-telemetry] drain errors",
            )
        ]
    if status == 404:
        # A token-gated scrape answers a caller without its token 404 too, so
        # the verdict says which of the two this could be.
        if scrape_token():
            message = "/metrics answered 404 to the configured scrape token"
            hint = (
                "Either no route serves /metrics, or the server's "
                "TELEMETRY_SCRAPE_TOKEN is not the one this doctor run read"
            )
        else:
            message = "Telemetry is on but /metrics answered 404"
            hint = (
                "Mount it: app.get('/metrics')(telemetry.prometheus_sink.handler); "
                "if it is gated by a scrape token, set TELEMETRY_SCRAPE_TOKEN "
                "for the doctor run so its probe presents the token"
            )
        return [
            CheckResult(
                name="metrics_endpoint",
                category="observability",
                status=CheckStatus.WARN,
                message=message,
                hint=hint,
            )
        ]
    return [
        CheckResult(
            name="metrics_endpoint",
            category="observability",
            status=CheckStatus.WARN,
            message=f"/metrics answered {status}",
            hint="A scrape must answer 200; anything else is a failed scrape",
        )
    ]


@doctor_check("observability", "security_log", order=40)
def check_security_log(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the running process can persist a security event.

    Read from the running server's own scrape, because whether
    `set_security_log` was called is a fact about that process — the doctor's
    own process never runs the application's startup hooks and would always
    answer None.
    """
    if not ctx.metrics_text:
        return [
            CheckResult(
                name="security_log",
                category="observability",
                status=CheckStatus.SKIP,
                message="No scrape available — cannot check the audit log",
                detail=no_scrape_reason(ctx),
                hint=(
                    "Start the server with telemetry enabled and /metrics "
                    "mounted, then re-run"
                ),
            )
        ]
    configured = series_value(ctx.metrics_text, _SECURITY_LOG_SERIES)
    if configured is None:
        return [
            CheckResult(
                name="security_log",
                category="observability",
                status=CheckStatus.SKIP,
                message="The scrape does not carry the audit-log gauge",
                detail=(
                    "The running server predates the gauge, or its telemetry "
                    "was enabled after the drain last sampled."
                ),
            )
        ]
    if configured >= 1:
        return [
            CheckResult(
                name="security_log",
                category="observability",
                status=CheckStatus.PASS,
                message="Security audit log configured",
            )
        ]
    debug = bool(get_setting("DEBUG"))
    return [
        CheckResult(
            name="security_log",
            category="observability",
            status=CheckStatus.WARN if debug else CheckStatus.FAIL,
            message="No security audit log is installed",
            detail=(
                "Login, logout, password reset, rate-limit and permission "
                "events are counted and then discarded, so after an incident "
                "there is no record of who did what, from where."
            ),
            hint=(
                "In a startup hook: log = SecurityLog(db); await "
                "log.ensure_table(); set_security_log(log)"
            ),
        )
    ]


@doctor_check("observability", "request_log", order=45)
def check_request_log(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the running process keeps a per-request record.

    Read from the running server's own scrape for the same reason the audit-log
    check is: whether an app installed `AccessLogMiddleware` is a fact about
    that process's middleware stack, which the doctor's own process never
    builds.
    """
    if not ctx.metrics_text:
        return [
            CheckResult(
                name="request_log",
                category="observability",
                status=CheckStatus.SKIP,
                message="No scrape available — cannot check the request log",
                detail=no_scrape_reason(ctx),
                hint=(
                    "Start the server with telemetry enabled and /metrics "
                    "mounted, then re-run"
                ),
            )
        ]
    configured = series_value(ctx.metrics_text, _REQUEST_LOG_SERIES)
    if configured is None:
        return [
            CheckResult(
                name="request_log",
                category="observability",
                status=CheckStatus.SKIP,
                message="The scrape does not carry the request-log gauge",
                detail=(
                    "The running server predates the gauge, or its telemetry "
                    "was configured before the logging package was imported."
                ),
            )
        ]
    if configured >= 1:
        return [
            CheckResult(
                name="request_log",
                category="observability",
                status=CheckStatus.PASS,
                message="Request logging installed",
            )
        ]
    return [
        CheckResult(
            name="request_log",
            category="observability",
            status=CheckStatus.WARN,
            message="No request logger is installed",
            detail=(
                "Only aggregate rates exist. A single slow or failing request "
                "cannot be traced back to its path, its caller or its user, "
                "and the trace correlation the logger provides has nothing to "
                "correlate."
            ),
            hint="app.use(AccessLogMiddleware())  # hyperdjango.logging.access",
        )
    ]


@doctor_check("observability", "span_ring_size", order=50)
def check_span_ring_size(ctx: DoctorContext) -> list[CheckResult]:
    """Whether TELEMETRY_SPAN_RING_CAPACITY will be accepted at startup (a power
    of two in range), and whether it holds a drain interval's sampled
    spans at the derived request rate. FAIL for a capacity the server
    refuses."""
    if not get_setting("TELEMETRY_ENABLED"):
        return [
            CheckResult(
                name="span_ring_size",
                category="observability",
                status=CheckStatus.SKIP,
                message="Telemetry disabled — no span ring in use",
            )
        ]
    capacity = int(get_setting("TELEMETRY_SPAN_RING_CAPACITY"))
    # The ring's own rule first, asked of the function telemetry bootstrap
    # asks. A capacity that is not a power of two, or outside the range, makes
    # the server refuse to start — so grading it by the drain arithmetic alone
    # certified configurations that could never boot.
    try:
        validate_span_ring_capacity(capacity)
    except ValueError as exc:
        return [
            CheckResult(
                name="span_ring_size",
                category="observability",
                status=CheckStatus.FAIL,
                message=f"Span ring capacity {capacity} will be refused at startup",
                detail=str(exc),
                hint=(
                    "Set TELEMETRY_SPAN_RING_CAPACITY to a power of 2 in "
                    f"[{SPAN_RING_MIN_CAPACITY}, {SPAN_RING_MAX_CAPACITY}] — "
                    "e.g. 16384"
                ),
                metric_value=str(capacity),
            )
        ]
    ratio = float(get_setting("TELEMETRY_SAMPLE_RATIO"))
    interval = float(get_setting("TELEMETRY_DRAIN_INTERVAL_SECONDS"))
    threads = resolve_thread_count().resolved
    rps_floor = threads * _REQUESTS_PER_THREAD_PER_SECOND
    needed = int(rps_floor * ratio * interval * _RING_HEADROOM)
    arithmetic = (
        f"{threads} threads x {_REQUESTS_PER_THREAD_PER_SECOND} rps x "
        f"ratio {ratio:g} x {interval:g}s drain x {_RING_HEADROOM:g} = {needed}"
    )
    if needed > capacity:
        return [
            CheckResult(
                name="span_ring_size",
                category="observability",
                status=CheckStatus.WARN,
                message=f"Span ring may be too small: {capacity} < {needed}",
                detail=arithmetic,
                hint=(
                    "Raise TELEMETRY_SPAN_RING_CAPACITY (power of 2), shorten "
                    "TELEMETRY_DRAIN_INTERVAL_SECONDS, or lower TELEMETRY_SAMPLE_RATIO. "
                    "Watch hyperdjango_telemetry_spans_dropped_total."
                ),
                metric_value=str(capacity),
            )
        ]
    return [
        CheckResult(
            name="span_ring_size",
            category="observability",
            status=CheckStatus.PASS,
            message=f"Span ring sized for the drain interval ({capacity} slots)",
            detail=arithmetic,
            metric_value=str(capacity),
        )
    ]


@doctor_check("observability", "log_autoinit", order=60)
def check_log_autoinit(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the framework's logging is installed at import
    (HYPERDJANGO_LOG_AUTOINIT not switched off). WARN when it is off: the
    stdlib bridge is missing and platform logs bypass the sinks."""
    # env-boundary: HYPERDJANGO_LOG_AUTOINIT is read by the logging package at
    # import time, before any settings machinery exists, so it is an
    # environment switch and not a setting; this check must read the same
    # source the package itself read.
    raw = os.environ.get("HYPERDJANGO_LOG_AUTOINIT", "")
    if raw.strip().lower() in {"0", "false", "no", "off"}:
        return [
            CheckResult(
                name="log_autoinit",
                category="observability",
                status=CheckStatus.WARN,
                message="Framework logging auto-init is switched off",
                detail=(
                    "The stdlib logging bridge is not installed, so every "
                    "logging.getLogger call in the platform — including the "
                    "500 traceback from the single error mapper — bypasses "
                    "the framework's sinks, format and trace correlation."
                ),
                hint="Unset HYPERDJANGO_LOG_AUTOINIT, or install the bridge yourself",
            )
        ]
    return [
        CheckResult(
            name="log_autoinit",
            category="observability",
            status=CheckStatus.PASS,
            message="Framework logging installed (stdlib bridge active)",
        )
    ]


@doctor_check("observability", "websocket_admission", order=70)
def check_websocket_admission(ctx: DoctorContext) -> list[CheckResult]:
    """How much of the WebSocket admission cap this process is holding.

    The cap is enforced natively, before the 101, and the occupancy is a
    native atomic — so the only honest reading of "how close is this process to
    refusing upgrades" comes from the native layer. The doctor used to report
    the cap from the settings side alone, which says what was asked for and
    nothing about what is in use; a process at 98% of its slots and a process
    with none open looked identical.
    """
    cfg = read_native_config()
    if not cfg.resolved:
        # Outside a serving process the snapshot holds compiled-in defaults,
        # where the cap reads 0 — and 0 means "uncapped". Reporting that as a
        # PASS said the opposite of the truth about the one limit that decides
        # when upgrades start getting 503: it printed "uncapped" on a
        # deployment whose setting resolves to a real cap. What a settings-only
        # process can honestly say is what a server WOULD resolve, from the
        # same function that resolves it at startup.
        predicted = resolve_ws_max_connections()
        return [
            CheckResult(
                name="websocket_admission",
                category="observability",
                status=CheckStatus.SKIP,
                message="No native server started in this process",
                detail=(
                    "Admission is enforced natively and its occupancy is a "
                    "native counter, so neither can be read from here. The "
                    "settings in this process would cap admission at "
                    + (f"{predicted}" if predicted > 0 else "no limit")
                    + "; run this check against a process that is serving to "
                    "see what it holds."
                ),
            )
        ]
    cap = cfg.ws_max_connections
    active = _ws_active_count()
    if cap <= 0:
        return [
            CheckResult(
                name="websocket_admission",
                category="observability",
                status=CheckStatus.PASS,
                message=f"WebSocket admission is uncapped ({active} open)",
                metric_value=str(active),
            )
        ]
    used = active / cap
    if used >= _WS_ADMISSION_WARN_RATIO:
        return [
            CheckResult(
                name="websocket_admission",
                category="observability",
                status=CheckStatus.WARN,
                message=f"WebSocket admission {active}/{cap} slots held",
                detail=(
                    "An upgrade past the cap is refused with 503 before the "
                    "101, so the next connections will be turned away."
                ),
                hint="Raise WEBSOCKET_MAX_CONNECTIONS, or shed idle connections",
                metric_value=str(active),
            )
        ]
    return [
        CheckResult(
            name="websocket_admission",
            category="observability",
            status=CheckStatus.PASS,
            message=f"WebSocket admission {active}/{cap} slots held",
            metric_value=str(active),
        )
    ]
