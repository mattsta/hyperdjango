"""
PrometheusSink — pull-based metric export via a `/metrics` HTTP endpoint.

Prometheus is a pull-based system: the Prometheus server scrapes
`/metrics` on the app at a configured interval (typically 15s).
This sink:

  1. On every `export_metrics(bytes)` callback from the drain loop,
     caches the latest Prometheus text exposition in `_cached_text`.
  2. Serves that cached bytes object directly from the HTTP
     handler with zero per-scrape computation — the handler just
     reads the atomic reference and returns it in a Response.

Span export is a no-op (Prometheus is metrics-only). Users who want
span data send it to a different sink (Stdout, InMemory, or a
user-provided adapter).

Usage:

    prom = PrometheusSink()
    app.use(TelemetryMiddleware(sinks=[prom]))   # Phase 4
    # and serve it at the one /metrics (hyperdjango.telemetry.scrape):
    app.mount_metrics(prom.handler)

Background-thread safety: `_cached_text` is a plain reference
assignment guarded by an atomic publish. On CPython 3.14t (free-
threading) single-assignment to a module/attribute slot is
thread-safe — the reader sees either the old bytes or the new
bytes, never a torn value. We don't need a lock.
"""

import time
from dataclasses import dataclass, field

from hyperdjango.response import Response
from hyperdjango.telemetry.collectors import collect_text
from hyperdjango.telemetry.health import _print_sink_error, scrape_decision
from hyperdjango.telemetry.metrics import _run_samplers, collect_prometheus_text


@dataclass(slots=True)
class PrometheusSink:
    """Pull-based sink serving `/metrics` from cached exposition text.

    The cached text is populated on every drain interval by the
    TelemetryMiddleware's background drain thread. If no drain has
    happened yet, the handler falls back to computing the exposition
    text on demand — this makes the sink usable WITHOUT the
    middleware (just mount `prom.handler` manually).
    """

    _cached_text: bytes = field(default=b"", init=False, repr=False)
    _cached_monotonic: float = field(default=0.0, init=False, repr=False)

    # ── TelemetrySink protocol ──────────────────────────────────────────────

    def export_metrics(self, prometheus_text: bytes) -> None:
        """Receive the latest exposition text from the drain thread."""
        self._cached_text = prometheus_text
        self._cached_monotonic = time.monotonic()

    def export_spans(self, spans: list[dict]) -> None:
        """No-op — Prometheus is metrics-only."""
        # The TelemetryMiddleware drain loop calls this with batches
        # of spans; we silently drop them. Users who want span
        # export register a different sink alongside this one.
        return

    def flush(self) -> None:
        """Nothing to flush — we're pull-based."""
        return

    def close(self) -> None:
        """Nothing to release."""
        return

    # ── HTTP handler ────────────────────────────────────────────────────────

    async def handler(self, request) -> Response:
        """Prometheus scrape handler — serve `_cached_text` when it is current.

        Two cases take the recompute path instead: no drain has populated the
        cache yet (an app mounting the sink without the middleware, which is
        supported), and a cache older than two drain intervals. Serving bytes
        that stale is serving a claim about a moment that has passed, and the
        recompute runs the samplers first so the liveness gauges in the served
        text describe now rather than the last tick a live worker managed.

        When the exporter is stale the answer is 503, not 200. A frozen 200 is
        indistinguishable from a healthy process with no traffic — the one
        answer a scraper cannot act on — whereas a 503 sets ``up == 0`` and
        trips the scrape-failure alert every Prometheus deployment has.
        """
        have_cache = bool(self._cached_text)
        age = time.monotonic() - self._cached_monotonic if have_cache else 0.0
        decision = scrape_decision(age, have_cache)
        if decision.recompute:
            # Samplers own state the registry cannot see on its own (pool
            # counters, queue depth, drain liveness). Errors are isolated the
            # same way the drain worker isolates them — a broken sampler must
            # not take down the scrape.
            for exc in _run_samplers():
                _print_sink_error("sampler", None, exc)
            body = collect_prometheus_text()
        else:
            body = self._cached_text
        # Scrape-time collectors (queries over durable state) after the
        # registry's series; each bounded, cached and isolated in collectors.
        body += await collect_text()
        return Response(
            status=decision.http_status,
            body=decision.note + body,
            headers={
                "content-type": "text/plain; version=0.0.4; charset=utf-8",
                "cache-control": "no-store",
            },
        )
