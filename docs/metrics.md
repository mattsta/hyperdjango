# Metrics

Prometheus-compatible metrics for monitoring HyperDjango applications in
production. The metric registry is native, so a counter costs one atomic
increment, and every series in the process — Python-side and native-side — comes
out of one scrape.

This page is the operator's view: how to turn the endpoint on, which series are
worth watching, and how to query them. The full catalogue, the tracing half,
sampling, sinks and the test helpers are in [Telemetry](telemetry.md), which is
the reference.

## Quick start

Telemetry is off by default and costs one branch when off. Turning it on is a
setting; wiring the scrape endpoint is two lines:

```python
from hyperdjango import HyperApp
from hyperdjango.telemetry import configure_from_settings

app = HyperApp("myapp")

telemetry = configure_from_settings(app)
if telemetry is not None and telemetry.prometheus_sink is not None:
    app.mount_metrics(telemetry.prometheus_sink.handler)
```

```bash
HYPER_TELEMETRY_ENABLED=1
HYPER_TELEMETRY_SERVICE_NAME=myapp
HYPER_TELEMETRY_SCRAPE_TOKEN=<at least 16 visible ASCII characters>
```

`configure_from_settings` installs the telemetry middleware (which emits the
HTTP series and one span per request), starts the background drain worker, and
registers the shutdown hook. It returns `None` when telemetry is disabled, so
those two lines are also what keeps `/metrics` off a process that is not
measuring anything.

## The scrape rule

A `/metrics` body exposes a deployment's metric names and traffic shape, so
every service serves it the same way, through one route with one rule
(`hyperdjango.telemetry.scrape`):

```python
telemetry = configure_from_settings(app)
if telemetry is not None and telemetry.prometheus_sink is not None:
    app.mount_metrics(telemetry.prometheus_sink.handler)
```

- **The scrape token.** `TELEMETRY_SCRAPE_TOKEN` (`HYPER_TELEMETRY_SCRAPE_TOKEN`;
  visible ASCII, at least 16 characters), presented as
  `Authorization: Scrape <token>`, is served. While it is rotated, the
  previous tokens in `TELEMETRY_SCRAPE_TOKEN_FALLBACKS` are served too, so
  Prometheus can move to the new one without a gap
  ([Runbooks → The scrape token](runbooks.md#the-scrape-token)).
- **`permission=`** — an option of the same route, for an operator's read:
  `app.mount_metrics(handler, permission="telemetry.read")` also serves a
  signed-in caller (a session or an API key — whatever the application's
  authentication put on `request.user`) holding that RBAC permission.
- **`identities=`** — an option too, for a service that authenticates its
  callers as service identities (`hyperdjango.auth.service_identity`):
  `app.mount_metrics(handler, identities=auth)` also serves a caller of that
  `ServiceIdentityAuth` (bearer token or client certificate) holding the
  `metrics` scope (or `*`). The check is the authority's own audited `gate`
  (action `metrics`), so a refused identity — and any other refused scrape on
  that service — writes the service's `metrics`/`denied` access row too.
  HyperSecret and HyperManager mount it so; an identity without `metrics` is
  refused like anyone else.
- **No token configured:** served only with `DEBUG` on (a development server
  needs no credential); with `DEBUG` off, to no one but a permission holder or
  an admitted identity.
- **Anything else** is the unified 404 — a gated route is not advertised —
  and is recorded the same way on every service: a
  `SecurityEvent.METRICS_SCRAPE_REFUSED` row in the security log (when the
  application installed one; its detail `reason=<reason>`) and a count in
  `hyperdjango_telemetry_scrapes_refused_total{reason}`, `reason` one of
  `no_credential`, `wrong_token`, `not_permitted`, `identity_refused`,
  `unknown_credential` (`ScrapeRefusal`). A served scrape records nothing: a
  poller would flood the trail.

No service registers `/metrics` itself
(`tests/test_services_mount_metrics_through_the_platform.py`).

```yaml
scrape_configs:
  - job_name: app
    authorization:
      type: Scrape
      credentials_file: /etc/prometheus/app-scrape-token
```

`hyper doctor`'s probe of `/metrics` reads the same setting and presents the
token, so the observability checks that read the running server's exposition
work against a gated scrape. Set `HYPER_TELEMETRY_SCRAPE_TOKEN` for the doctor
run as for the server. `Scrape` rather than `Bearer`: a `Bearer` credential is
an API key to the platform's key authentication.

A route that serves `/metrics` any other way — `app.get("/metrics")` — is
ungated; `hyper doctor`'s `security/metrics_ungated` check FAILs it.

## What is exposed

Each series is registered by the module that owns it, at import, and appears in
the scrape whether or not it has samples yet. The exceptions are
`hyperdjango_native_decode_failures_total` and
`hyperdjango_native_catalog_lookup_failures_total`, which register the first
time they have something to say: a driver that never fails a decode, or never
fails to read its database's catalogue for a column type, publishes no series,
and its absence therefore means the same thing as a zero.

| Group            | Series                                                                                                                                                                                                                                                    |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| HTTP             | `hyperdjango_http_requests_total` (method, status, tenant_kind), `hyperdjango_http_request_duration_seconds` (method, tenant_kind)                                                                                                                        |
| Database         | `hyperdjango_db_queries_total`, `hyperdjango_db_query_duration_seconds{kind}`, `hyperdjango_db_slow_queries_total{kind}`                                                                                                                                  |
| Connection pool  | `hyperdjango_pool_total_connections`, `hyperdjango_pool_in_use_connections`, `hyperdjango_pool_available_connections`, `hyperdjango_pool_waiters`, `hyperdjango_pool_max_waiters`, `hyperdjango_pool_acquires`, `hyperdjango_pool_timeouts`               |
| Pool health      | `hyperdjango_db_pool_healthy`, `hyperdjango_db_pool_heartbeat_consecutive_failures`, `hyperdjango_db_pool_heartbeat_latency_avg_microseconds`, `hyperdjango_db_pool_heartbeat_latency_p99_microseconds`                                                   |
| Caching          | `hyperdjango_query_cache_total{result}`, `hyperdjango_query_cache_invalidations_total{scope}`, `hyperdjango_cache_operations_total`, `hyperdjango_cache_ops_total`                                                                                        |
| Native server    | `hyperdjango_native_responses_total`, `hyperdjango_native_static_responses_total`, `hyperdjango_native_connections_active`, `hyperdjango_native_response_degraded_total`                                                                                  |
| Native driver    | `hyperdjango_native_decode_failures_total`, `hyperdjango_native_catalog_lookup_failures_total`                                                                                                                                                            |
| Refusals         | `hyperdjango_rate_limit_hits_total{backend}`, `hyperdjango_csrf_violations_total{reason}`, `hyperdjango_idempotency_total{result}`, `hyperdjango_guard_denials_total{reason}`, `hyperdjango_rest_permission_denials_total`, `hyperdjango_rest_throttled_total`                                     |
| Authentication   | `hyperdjango_session_auth_total{result}`, `hyperdjango_auth_events_total`, `hyperdjango_org_api_key_auth_total`                                                                                                                                           |
| Dead letters     | `hyperdjango_dead_letters_total{subsystem}` (items that became dead letters), `hyperdjango_dead_letters_requeued_total{subsystem}` (put back by an operator), `hyperdjango_dead_letters{subsystem}` (held now: tasks, webhooks) -- `subsystem` one of jobs, tasks, messaging, outcalls, webhooks, changefeed, deadlines |
| Tasks            | `hyperdjango_tasks_enqueued_total`, `hyperdjango_tasks_finished_total`, `hyperdjango_tasks_retried_total` (automatic retries), `hyperdjango_tasks_queue_depth`, `hyperdjango_tasks_workers_live` |
| Jobs             | `hyperdjango_jobs_enqueued_total`, `hyperdjango_jobs_backlog_depth`, `hyperdjango_jobs_backlog_oldest_age_seconds`, `hyperdjango_jobs_inflight`, `hyperdjango_jobs_inflight_oldest_age_seconds`, `hyperdjango_jobs_workers_live`, `hyperdjango_jobs_circuits_open`, `hyperdjango_jobs_attempts_total{outcome}`, `hyperdjango_jobs_claimed_total{how}` and the rest of `hyperdjango/jobs/metrics.py` (registered by an application that installs a `JobQueue`) |
| Metering         | `hyperdjango_meter_events_buffered_total`, `hyperdjango_meter_events_flushed_total`, `hyperdjango_meter_flush_failures_total`, `hyperdjango_meter_hook_failures_total{hook}`, `hyperdjango_quota_decisions_total{result}`                                 |
| Telemetry itself | `hyperdjango_telemetry_drain_ticks_total`, `hyperdjango_telemetry_drain_age_seconds`, `hyperdjango_telemetry_spans_dropped_total`, `hyperdjango_telemetry_sink_errors_total`, `hyperdjango_telemetry_scrapes_refused_total`                                                                            |

[Telemetry](telemetry.md) carries the complete table, with every label set and
what a healthy value looks like.

Every queued subsystem counts the work it gives up on in one family
([Dead letters](deadletters.md)), so "anything dead-lettered" is one alert,
`sum by (subsystem) (rate(hyperdjango_dead_letters_total[5m])) > 0`. A
subsystem's `*_retried_total` is its automatic retries; an operator's re-arm
is `hyperdjango_dead_letters_requeued_total`. No rate is exported as a gauge:
a scraper takes `rate()` of the counter (`hyperdjango_jobs_attempts_total`,
`hyperdjango_jobs_enqueued_total`). `tests/test_dead_letter_metrics_one_family.py`
holds the family, and one name prefix per module.

Two groups have a property worth knowing. The pool HEALTH series are registered
only while a heartbeat is actually running, because a health gauge reading 0 in
a process that is not measuring would page someone: no heartbeat, no series. The
native server's series are registered by its first worker thread, so they appear
once the server has served something.

Reading the cache series: `scope="shared"` counts the version bumps that reached
a shared store, so a process whose `scope="table"` rate is non-zero while its
`scope="shared"` rate is zero is invalidating locally and publishing nothing —
the other workers keep serving what it just dropped. And `op="evict"` is the
number that separates "this cache is too small" from "an invalidation storm";
nothing else distinguishes them.

## Configuration

| Setting                    | Default          | Effect                                                |
| -------------------------- | ---------------- | ----------------------------------------------------- |
| `TELEMETRY_ENABLED`        | `False`          | The master switch; off costs one branch per metric    |
| `TELEMETRY_SERVICE_NAME`   | `hyperdjango`    | Names the service on spans                            |
| `TELEMETRY_SINKS`          | `["prometheus"]` | Which sinks the drain worker feeds                    |
| `TELEMETRY_DRAIN_INTERVAL_SECONDS` | `1.0`            | Seconds between drains, and between sampler ticks     |
| `DB_HEALTHCHECK_ENABLED`   | `False`          | Runs the pool heartbeat, publishing the health series |
| `DB_HEALTHCHECK_INTERVAL_SECONDS`  | `15`             | Seconds between heartbeats                            |

All resolve through the four-tier settings order, so pool health is a setting
rather than wiring:

```bash
HYPER_DB_HEALTHCHECK_ENABLED=1
HYPER_DB_HEALTHCHECK_INTERVAL_SECONDS=15
```

```
hyperdjango_db_pool_healthy{pool="default"}                             1
hyperdjango_db_pool_heartbeat_latency_p99_microseconds{pool="default"}  940
```

## Prometheus integration

### Scrape config

```yaml
scrape_configs:
  - job_name: "hyperdjango"
    static_configs:
      - targets: ["localhost:8000"]
    metrics_path: "/metrics"
    scrape_interval: 15s
```

### Dashboard queries

```promql
# Request rate
rate(hyperdjango_http_requests_total[5m])

# P99 latency
histogram_quantile(0.99, rate(hyperdjango_http_request_duration_seconds_bucket[5m]))

# Error rate
sum(rate(hyperdjango_http_requests_total{status=~"5.."}[5m]))
  / sum(rate(hyperdjango_http_requests_total[5m]))

# Pool utilization
hyperdjango_pool_in_use_connections / hyperdjango_pool_total_connections

# Requests blocked waiting for a connection
hyperdjango_pool_waiters

# Query-cache hit rate
sum(rate(hyperdjango_query_cache_total{result="hit"}[5m]))
  / sum(rate(hyperdjango_query_cache_total[5m]))

# The exporter itself is alive
hyperdjango_telemetry_drain_age_seconds
```

## Programmatic access

The same exposition the endpoint serves, as bytes:

```python
from hyperdjango.telemetry.metrics import collect_prometheus_text

text = collect_prometheus_text().decode("utf-8")
```

An application registers its own series the way the platform does — at module
level, so registration happens once at import:

```python
from hyperdjango.telemetry import metrics

orders_placed = metrics.Counter("myapp_orders_placed_total", "Orders placed.")
checkout_seconds = metrics.Histogram("myapp_checkout_seconds", "Checkout latency.")

orders_placed.inc()
checkout_seconds.observe(0.042)
```

Keep label sets bounded — an enum, never a per-user or per-path value.

## Output format

The endpoint returns Prometheus text exposition format (version 0.0.4):

```
# HELP hyperdjango_http_requests_total HTTP requests by method and status.
# TYPE hyperdjango_http_requests_total counter
hyperdjango_http_requests_total{method="GET",status="200",tenant_kind="org"} 15234
hyperdjango_http_requests_total{method="POST",status="201",tenant_kind="none"} 892

# HELP hyperdjango_http_request_duration_seconds HTTP request duration in seconds.
# TYPE hyperdjango_http_request_duration_seconds histogram
hyperdjango_http_request_duration_seconds_bucket{method="GET",tenant_kind="org",le="0.001"} 4521
hyperdjango_http_request_duration_seconds_bucket{method="GET",tenant_kind="org",le="0.005"} 9832
```

Response headers:

- `Content-Type: text/plain; version=0.0.4; charset=utf-8`
- `Cache-Control: no-store`
