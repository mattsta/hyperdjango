"""
The telemetry exporter can be seen to be alive, and lost spans are counted.

# hyper-test: unit

What was wrong
--------------
Every series the platform exports was conditional on a background thread that
nothing watched. ``PrometheusSink.handler`` served ``_cached_text``, which only
the drain thread refreshed, so when that thread died the scrape kept answering
HTTP 200 with the last good exposition — forever, with flat counters that
Prometheus reads as "no traffic" rather than "no exporter". The audit probe
drove 50 more requests past a killed drain thread and watched ``/metrics``
serve 768 while the registry held 818, at 200.

Separately, the native span ring returns the same sentinel handle for a span
the sampler declined and for one it had no slot for, and the one native counter
conflates them, so a ring sized for 1% sampling silently lost two thirds of its
spans at ratio 1.0 with nothing in the scrape saying so.

And ``configure_from_settings`` had no re-entry guard: called twice on one app
it wired two middlewares, two drain threads and two shutdown hooks, double
counting every HTTP metric and leaving the second caller holding a sink that
was not the one serving the app's ``/metrics``.

What this proves
----------------
* A completed drain moves ``hyperdjango_telemetry_drain_ticks_total`` and
  stamps ``hyperdjango_telemetry_last_drain_unixtime``.
* A span that was sampled and found no slot is counted as
  ``hyperdjango_telemetry_spans_dropped_total{reason="ring_full"}``; an
  unsampled span is not counted, because it is policy and not loss.
* With the drain thread dead, ``/metrics`` answers 503, reports
  ``drain_workers_live 0``, and serves the CURRENT counter values rather than
  the frozen pre-death ones.
* A cleanly stopped (or never started) exporter still answers 200 — the 503 is
  about staleness, not about the absence of a drain worker.
* A second ``configure_from_settings(app)`` returns the first bootstrap and
  adds no middleware and no shutdown hook.

Reverting any one of those fixes fails the corresponding checks here.
"""

import asyncio

from hyperdjango import HyperApp, Response
from hyperdjango.conf import DEFAULTS
from hyperdjango.telemetry import configure_from_settings, drain_status
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.health import (
    DROP_REASON_RING_FULL,
    register_drain,
    unregister_drain,
)
from hyperdjango.telemetry.sampling import AlwaysSample, NeverSample
from hyperdjango.telemetry.tracing import Tracer
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main

RING_SLOTS = 256


class _ScrapeRequest:
    """The minimum a Prometheus scrape handler reads off a request."""

    method = "GET"
    path = "/metrics"
    headers: dict[str, str] = {}


def _scrape_text() -> str:
    return _tel_metrics.collect_prometheus_text().decode("utf-8")


def _series_value(text: str, name: str, labels: dict[str, str] | None = None) -> float:
    """Value of the first matching exposition line, 0.0 when absent.

    Order-independent on labels so the assertions do not depend on the
    registration order of a shared module-level singleton.
    """
    for line in text.splitlines():
        if not line or line.startswith("#") or not line.startswith(name):
            continue
        head, _, value_str = line.rpartition(" ")
        try:
            value = float(value_str)
        except ValueError:
            continue
        if labels is None:
            if head == name:
                return value
            continue
        if not head.startswith(name + "{") or not head.endswith("}"):
            continue
        parts: dict[str, str] = {}
        for kv in head[len(name) + 1 : -1].split(","):
            if "=" not in kv:
                continue
            key, raw = kv.split("=", 1)
            parts[key.strip()] = raw.strip().strip('"')
        if all(parts.get(k) == v for k, v in labels.items()):
            return value
    return 0.0


def _http_total(text: str) -> float:
    return _series_value(
        text,
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200"},
    )


def main() -> bool:
    DEFAULTS["TELEMETRY_ENABLED"] = True
    DEFAULTS["TELEMETRY_SAMPLE_RATIO"] = 1.0
    DEFAULTS["TELEMETRY_SINKS"] = ["prometheus"]
    DEFAULTS["TELEMETRY_DRAIN_INTERVAL_SECONDS"] = 600.0
    DEFAULTS["TELEMETRY_SPAN_RING_CAPACITY"] = RING_SLOTS

    app = HyperApp()

    @app.get("/")
    async def index(request):
        return Response.json({"ok": True})

    tel = configure_from_settings(app)
    check("bootstrap built", tel is not None)
    if tel is None:
        return finish()
    sink = tel.prometheus_sink
    check("prometheus sink attached", sink is not None)
    if sink is None:
        return finish()

    # ── Re-entry guard ─────────────────────────────────────────────────────
    middleware_count = len(app._middleware._middleware or [])
    shutdown_count = len(app._on_shutdown)
    again = configure_from_settings(app)
    check("second configure returns the SAME bootstrap", again is tel)
    check(
        "second configure adds no middleware",
        len(app._middleware._middleware or []) == middleware_count,
        f"{middleware_count} -> {len(app._middleware._middleware or [])}",
    )
    check(
        "second configure adds no shutdown hook",
        len(app._on_shutdown) == shutdown_count,
        f"{shutdown_count} -> {len(app._on_shutdown)}",
    )
    check(
        "second configure starts no second drain worker",
        again is not None and again.middleware._worker is tel.middleware._worker,
    )

    client = TestClient(app)

    # ── Drain liveness is counted ──────────────────────────────────────────
    ticks_before = _series_value(
        _scrape_text(), "hyperdjango_telemetry_drain_ticks_total"
    )
    tel.middleware.drain_now()
    text = _scrape_text()
    ticks_after = _series_value(text, "hyperdjango_telemetry_drain_ticks_total")
    check(
        "a completed drain moves drain_ticks_total",
        ticks_after >= ticks_before + 1,
        f"{ticks_before} -> {ticks_after}",
    )
    check(
        "last_drain_unixtime is stamped",
        _series_value(text, "hyperdjango_telemetry_last_drain_unixtime") > 0,
    )
    check(
        "span ring capacity is exported",
        _series_value(text, "hyperdjango_telemetry_span_ring_capacity") == RING_SLOTS,
        f"got {_series_value(text, 'hyperdjango_telemetry_span_ring_capacity')}",
    )
    check(
        "the live worker counts as alive",
        _series_value(text, "hyperdjango_telemetry_drain_workers_live") >= 1,
    )

    # ── Span loss is counted, and only real loss ───────────────────────────
    dropped_label = {"reason": DROP_REASON_RING_FULL}
    dropped_before = _series_value(
        _scrape_text(), "hyperdjango_telemetry_spans_dropped_total", dropped_label
    )
    always = Tracer("drop-probe", sampler=AlwaysSample())
    for _ in range(RING_SLOTS * 3):
        with always.start_span("fill"):
            pass
    dropped_after = _series_value(
        _scrape_text(), "hyperdjango_telemetry_spans_dropped_total", dropped_label
    )
    check(
        "a sampled span with no free ring slot is counted as lost",
        dropped_after >= dropped_before + 1,
        f"{dropped_before} -> {dropped_after} over {RING_SLOTS * 3} spans "
        f"into {RING_SLOTS} slots",
    )

    never = Tracer("unsampled-probe", sampler=NeverSample())
    dropped_pre_unsampled = _series_value(
        _scrape_text(), "hyperdjango_telemetry_spans_dropped_total", dropped_label
    )
    for _ in range(200):
        with never.start_span("declined"):
            pass
    check(
        "an unsampled span is NOT counted as lost",
        _series_value(
            _scrape_text(), "hyperdjango_telemetry_spans_dropped_total", dropped_label
        )
        == dropped_pre_unsampled,
    )

    # ── A healthy exporter scrapes 200 ─────────────────────────────────────
    healthy = asyncio.run(sink.handler(_ScrapeRequest()))
    check("healthy scrape answers 200", healthy.status == 200, f"got {healthy.status}")

    # ── A dead drain thread ────────────────────────────────────────────────
    for _ in range(20):
        client.get("/")
    tel.middleware.drain_now()
    frozen = _http_total(sink._cached_text.decode("utf-8"))

    # Kill the loop the way a crash would: the thread exits without anyone
    # calling shutdown(), so nothing deregisters the worker.
    worker = tel.middleware._worker
    worker._stop_event.set()
    if worker._thread is not None:
        worker._thread.join(timeout=2.0)
    check("drain thread is dead", not worker.health.is_alive())

    for _ in range(20):
        client.get("/")
    live = _http_total(_scrape_text())
    check(
        "the registry moved past the cached value",
        live > frozen,
        f"cached={frozen} live={live}",
    )

    status = drain_status()
    check("drain status reports stale", status.stale, f"{status}")
    check("drain status names the reason", "dead" in status.reason, status.reason)

    served = asyncio.run(sink.handler(_ScrapeRequest()))
    body = served.body.decode("utf-8")
    check(
        "a stale exporter scrapes 503, not a frozen 200",
        served.status == 503,
        f"got {served.status}",
    )
    check(
        "the 503 body says why",
        "telemetry exporter is stale" in body,
        body.splitlines()[0] if body else "<empty>",
    )
    check(
        "the stale scrape serves current values, not the frozen ones",
        _http_total(body) == live,
        f"served={_http_total(body)} live={live} frozen={frozen}",
    )
    check(
        "workers_live reports 0 with the thread dead",
        _series_value(body, "hyperdjango_telemetry_drain_workers_live") == 0,
    )

    # ── A deregistered exporter is not stale ───────────────────────────────
    unregister_drain(worker.health)
    check("no registered worker is not stale", not drain_status().stale)
    clean = asyncio.run(sink.handler(_ScrapeRequest()))
    check(
        "a cleanly stopped exporter still scrapes 200",
        clean.status == 200,
        f"got {clean.status}",
    )
    register_drain(worker.health)
    unregister_drain(worker.health)

    tel.middleware.shutdown()
    return finish()


if __name__ == "__main__":
    run_main(main)
