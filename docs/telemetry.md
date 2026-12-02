# HyperDjango Telemetry

The `hyperdjango.telemetry` package gives you **native Prometheus
metrics + OpenTelemetry-style distributed tracing in one module**,
backed by a lock-free Zig ring buffer and a runtime-dynamic metric
registry. Zero cost when disabled; ≤3% overhead at production
sampling rates; no protobuf anywhere.

- [Why a unified telemetry layer?](#why-a-unified-telemetry-layer)
- [Quick start (5 lines)](#quick-start-5-lines)
- [Architecture](#architecture)
- [Enabling + configuring](#enabling-configuring)
- [Metrics — Counter, Gauge, Histogram](#metrics-counter-gauge-histogram)
- [Tracing — Tracer, Span, context](#tracing-tracer-span-context)
- [Sampling policies](#sampling-policies)
- [Sinks — Prometheus / Stdout / InMemory / custom](#sinks-prometheus-stdout-inmemory-custom)
- [Middleware + background drain](#middleware-background-drain)
- [W3C trace-context propagation](#w3c-trace-context-propagation)
- [Tests — assertions API](#tests-assertions-api)
- [Performance](#performance)
- [Example: bookstore_api](#example-bookstore_api)
- [FAQ](#faq)

## Why a unified telemetry layer?

Most Python frameworks split observability into two packages: one
for Prometheus (counters + histograms) and one for OpenTelemetry
(spans + traces). Both end up doing the same work — allocating a
Python object per event, taking a lock to update state, then
serializing. HyperDjango pushes both into a single Zig-backed
pipeline:

- **Counter / Gauge / Histogram** writes are atomic RMWs on the calling
  thread's own shard (a gauge is one cell), found through
  pre-registered native handles. ~107 ns per inc
  under ReleaseFast.
- **Spans** claim a slot in a 16384-entry MPSC ring buffer via a
  single CAS on the slot state. Slot layout is compile-asserted
  to 384 bytes (64B header + 64B name + 128B attrs + 128B events). ~107 ns per span_start
  - end cycle.
- **Drain** to Prometheus text + OpenTelemetry JSON dicts happens
  in a dedicated background thread at a configurable interval
  (default 1 s) — never on the request path.

One import, one `enable()`, one middleware, one sink list.

## Quick start (5 lines)

```python
from hyperdjango import HyperApp
from hyperdjango.telemetry import configure_from_settings

app = HyperApp()
telemetry = configure_from_settings(app)
if telemetry is not None and telemetry.prometheus_sink is not None:
    app.mount_metrics(telemetry.prometheus_sink.handler)
```

Then set `HYPER_TELEMETRY_ENABLED=1` in your environment and hit
`curl http://localhost:8000/metrics` (a development server, `DEBUG` on; in
production the scrape presents `TELEMETRY_SCRAPE_TOKEN` — see
[Metrics](metrics.md#the-scrape-rule)). You'll see per-request HTTP
counters, DB query histograms, and anything else the platform
instruments automatically.

## Architecture

```
┌───────────────────────────────┐
│ Application code              │
│   tracer.start_span("work")   │
│   counter.inc()               │
│   histogram.observe(0.037)    │
└──────────┬────────────────────┘
           │
┌──────────▼─────────────────┐   ┌─────────────────────────┐
│ hyperdjango.telemetry      │   │ TelemetryMiddleware     │
│   Counter / Histogram ─────┼──►│   per-request span      │
│   Tracer / Span            │   │   HTTP metric emit      │
└──────────┬─────────────────┘   │   W3C propagation       │
           │                     └──────────┬──────────────┘
           │ FFI                            │
┌──────────▼─────────────────┐               │ every 1s
│ zig/src/metrics_py.zig     │               ▼
│   atomic counter registry  │   ┌─────────────────────────┐
│   span_ring.zig (16384)    │◄──┤ _DrainWorker (daemon)   │
│   UTF-8 safe truncation    │   │   _span_drain() →       │
└──────────┬─────────────────┘   │   list[dict]            │
           │                     └──────────┬──────────────┘
           │ Prometheus text     │ span batch + metrics text
           └──────────┬──────────┴────────┐
                      ▼                   ▼
           ┌───────────────┐   ┌──────────────────┐
           │ PrometheusSink│   │ StdoutSink /     │
           │   /metrics    │   │ InMemorySink /   │
           │   handler     │   │ user adapter     │
           └───────────────┘   └──────────────────┘
```

## Enabling + configuring

Every telemetry knob is a **first-class HyperDjango setting** in
`hyperdjango.conf`, NOT a hardcoded env-var-only flag. They flow
through the same 4-tier resolution that every other framework
setting uses:

```
Django settings.py  →  HYPER_*  env var  →  .env file  →  DEFAULTS
   (highest)                                                (lowest)
```

So you can set them via whichever layer fits your deployment:

| Source                 | When to use                                                    |
| ---------------------- | -------------------------------------------------------------- |
| `DEFAULTS` dict        | Framework default — shipped value, never edit by hand          |
| `.env` file            | Local dev / CI — checked in or per-environment overlay         |
| `HYPER_*` env var      | Container deployments (k8s, ECS, Heroku, systemd unit)         |
| Django `settings.py`   | Apps using the Django integration — `TELEMETRY_ENABLED = True` |
| `patch.dict(DEFAULTS)` | Tests — `unittest.mock.patch.dict` for fixture setup           |

The full setting list (also visible in
`hyperdjango.conf.SETTING_DEFINITIONS`):

| Setting                          | Default          | Type      | Range / choices              |
| -------------------------------- | ---------------- | --------- | ---------------------------- |
| `TELEMETRY_ENABLED`              | `False`          | bool      | master switch                |
| `TELEMETRY_SERVICE_NAME`         | `hyperdjango`    | str       | tracer name                  |
| `TELEMETRY_SAMPLE_RATIO`         | `0.01`           | float     | 0.0 - 1.0                    |
| `TELEMETRY_DRAIN_INTERVAL_SECONDS`       | `1.0`            | float     | 0.01 - 300.0 seconds         |
| `TELEMETRY_EXTRACT_TRACEPARENT`  | `True`           | bool      | honor inbound W3C header     |
| `TELEMETRY_SINKS`                | `["prometheus"]` | list[str] | prometheus / stdout / memory |
| `TELEMETRY_SPAN_RING_CAPACITY`   | `16384`          | int       | power of 2, 256 - 16777216   |
| `TELEMETRY_AUTO_LOG_CORRELATION` | `True`           | bool      | auto-inject trace_id in logs |

`configure_from_settings()` reads ALL of these via
`hyperdjango.conf.get_setting()`, which means whichever layer you
choose to set them in, the rest of the framework sees the same
value. There is no separate "telemetry env var subsystem".

### 1. Bootstrap from settings (recommended)

```python
from hyperdjango import HyperApp
from hyperdjango.telemetry import configure_from_settings

app = HyperApp()
telemetry = configure_from_settings(app)
if telemetry is not None and telemetry.prometheus_sink is not None:
    app.mount_metrics(telemetry.prometheus_sink.handler)
```

Then set the values from any layer you want:

```python
# Option A: Django integration
# settings.py
TELEMETRY_ENABLED = True
TELEMETRY_SAMPLE_RATIO = 0.05
TELEMETRY_SPAN_RING_CAPACITY = 65536
```

```bash
# Option B: env vars / .env file
HYPER_TELEMETRY_ENABLED=1
HYPER_TELEMETRY_SAMPLE_RATIO=0.05
HYPER_TELEMETRY_SPAN_RING_CAPACITY=65536
```

```python
# Option C: tests
from unittest.mock import patch
from hyperdjango.conf import DEFAULTS

with patch.dict(DEFAULTS, {"TELEMETRY_ENABLED": True, "TELEMETRY_SAMPLE_RATIO": 1.0}):
    bootstrap = configure_from_settings(app)
```

`configure_from_settings` auto-wires `app.use(middleware)` and
`app.on_shutdown(middleware.shutdown, after_task_drain=True)`, and returns a
`TelemetryBootstrap` dataclass holding the sinks so you can mount
their handlers.

`configure_from_settings(app, debug_defaults=True)` gives an application
served in DEBUG the development defaults — telemetry on, every request
sampled — written to the DEFAULTS tier, so an operator's
`TELEMETRY_ENABLED` / `TELEMETRY_SAMPLE_RATIO` still wins. With DEBUG off it
changes nothing. The bundled services pass it rather than writing the two
defaults themselves.

### 2. Programmatic (full control, no settings)

```python
from hyperdjango.telemetry import (
    Tracer,
    TelemetryMiddleware,
    PrometheusSink,
    StdoutSink,
    enable,
    ParentBased,
    RatioSample,
)

enable()
tracer = Tracer("myapp", sampler=ParentBased(root=RatioSample(0.05)))
prom = PrometheusSink()
middleware = TelemetryMiddleware(
    tracer=tracer,
    sinks=[prom, StdoutSink()],
    drain_interval_seconds=0.5,
)
app.use(middleware)
app.on_shutdown(middleware.shutdown, after_task_drain=True)
app.mount_metrics(prom.handler)
```

### 3. Tests (enable + InMemorySink)

```python
from hyperdjango.telemetry import (
    InMemorySink,
    TelemetryMiddleware,
    Tracer,
    AlwaysSample,
    enable,
)

enable()
sink = InMemorySink()
tracer = Tracer("t", sampler=AlwaysSample())
mw = TelemetryMiddleware(tracer=tracer, sinks=[sink])
app.use(mw)
# ...drive test requests...
mw.drain_now()
assert len(sink.spans) >= 1
```

## Metrics — Counter, Gauge, Histogram

Six classes cover the full Prometheus type surface:

```python
from hyperdjango.telemetry import (
    Counter,
    CounterVec,
    Gauge,
    GaugeVec,
    Histogram,
    HistogramVec,
)

# Non-labeled counter — per-thread cells, summed at scrape
requests = Counter("myapp_requests_total", "Total requests")
requests.inc()  # +1
requests.inc(5)  # +5

# Labeled counter (CounterVec) — one series per label combo
http = CounterVec(
    "myapp_http_total",
    "HTTP requests by method/status",
    label_names=("method", "status"),
)
http.inc({"method": "GET", "status": "200"})
http.inc_tuple(("POST", "500"))  # fast-path when labels are already ordered

# Gauge — goes up and down; ONE cell, last writer wins (see below)
open_sockets = Gauge("myapp_open_sockets", "Open WebSocket connections")
open_sockets.inc()  # on connect
open_sockets.dec()  # on close
open_sockets.set(42)  # a sampler publishing authoritative state

# Labeled gauge (GaugeVec) — one series per label combo, set-only.
# Every gauge vector the platform ships is written by a sampler that
# publishes authoritative state whole, so there is no inc/dec.
pool_waiters = GaugeVec(
    "myapp_pool_waiters",
    "Threads blocked waiting for a connection, by pool",
    label_names=("pool",),
)
pool_waiters.set({"pool": "replica"}, 3)
pool_waiters.set_tuple(("default",), 0)  # fast-path, labels already ordered

# Histogram — default buckets tuned for request durations (ms-scale)
duration = Histogram("myapp_request_duration_seconds", "Request duration")
duration.observe(0.037)
```

**Zero cost when disabled**: every method starts with a `_enabled`
bool check that short-circuits to a return. One `LOAD_GLOBAL` +
branch — ~20-30 ns when telemetry is off.

**Thread-safe, and built for width**: every write is an atomic RMW on
the native side, callable from any thread under free-threading, and
the hot kinds write only memory their own thread owns. A counter
bumps its thread's cache-line cell; a histogram observes into its
thread's shard (count, sum and buckets, allocated on the thread's
first observation); a scrape sums the cells and shards. A vector
finds an existing label set in an insert-only table with no lock and
no write — only the first write of a NEW combination takes the
vector's mutex. Measured at 24 threads against the machine's own
control: `Counter.inc` ~80–90 %, `CounterVec.inc_tuple` ~110 %,
`Histogram.observe` ~100 %, `HistogramVec.observe_tuple` ~115 %
(the `metric_*` rows in `benchmarks/scaling/LEDGER.md`).

A **gauge is one cell**, and that is its contract: `set(v)` is
last-writer-wins, which per-thread shards summed at scrape cannot keep.
Write gauges from samplers (once per drain tick) or on a connection's
open and close — never per request. A per-request in-flight count
belongs in a pair of counters, or in per-thread cells reconciled into
the gauge periodically, as the native server's in-flight gauge does.

**Label cardinality**: keep the product of possible label values
**below ~1000**. Each unique combination permanently allocates a time
series in memory — a histogram combination allocates its buckets too,
and nothing evicts. Prometheus best-practice applies: never use
unbounded values (user IDs, request IDs, URLs with query strings) as
labels, and never a value a caller chooses. A vector is capped at 2,048
combinations and refuses further ones, because a platform primitive
handed the wrong string should degrade rather than grow until the scrape
endpoint is what falls over first. Intern a caller-supplied value against
a fixed table before it becomes a label — the HTTP metrics fold every
method outside the nine RFC verbs into `other`.

## Tracing — Tracer, Span, context

```python
from hyperdjango.telemetry import Tracer, STATUS_OK, STATUS_ERROR

tracer = Tracer("myapp")

# Sync context manager
with tracer.start_span("compute_recommendations") as span:
    span.set_attr("user_id", user.id)
    span.set_attr("batch_size", 100)
    result = heavy_work()
    # span.end() is called automatically on exit

# Async context manager
async with tracer.start_span_async("fetch_remote") as span:
    span.set_attr("url", url)
    response = await client.get(url)
    span.set_attr("http.status_code", response.status)


# Decorator (detects async vs sync automatically)
@tracer.trace("list_books")
async def list_books(request): ...


@tracer.trace()  # defaults to fn.__qualname__
def compute_totals(): ...
```

Every span started inside another span inherits the parent's
`trace_id` via `contextvars.ContextVar`. No manual plumbing is
required — nested spans in async handlers, `asyncio.gather`, and
child threads all see the correct parent automatically.

### Status codes

```python
STATUS_UNSET = 0  # default
STATUS_OK = 1
STATUS_ERROR = 2
```

An exception raised inside `start_span()` auto-sets
`status=ERROR` with `error.type` + `error.message` attributes before
re-raising.

### Span attribute model — what fits, what doesn't

Each span slot in the native ring has a **128-byte packed buffer**
for ALL attributes. Each attribute is stored as
`[key_len][val_len][key_bytes][val_bytes]`, so a typical
`http.method=GET` (12 bytes) leaves room for ~10 short attributes.
This is sized for the OpenTelemetry semantic conventions (short
key/value pairs identifying the request, user, tenant, etc.) — not
for arbitrary blobs.

| Attribute kind                         | Fits in 128B? | Where it belongs            |
| -------------------------------------- | ------------- | --------------------------- |
| `http.method`, `http.status_code`      | yes           | span.set_attr               |
| `user.id`, `tenant`, `region`          | yes           | span.set_attr               |
| `db.statement` (short table query)     | usually       | span.set_attr               |
| `http.user_agent` (browser UA string)  | usually       | span.set_attr               |
| Stack trace, full SQL query, JSON body | **no**        | logger w/ trace correlation |
| Long error message + context           | **no**        | logger w/ trace correlation |
| Binary blob, file upload metadata      | **no**        | logger w/ trace correlation |

**Overflow behavior**: when `set_attr()` would exceed the 128-byte
budget, it silently drops the attribute. This is by design — span
recording must never throw or block the request path. The dropped
attributes are visible at drain time via the `attrs_used` field on
the slot (currently exposed only to internal tooling).

**Fast-path methods**: when you know the value type at
call time, use the typed fast-paths instead of the generic
`set_attr`. They skip the 4-branch `isinstance` ladder that
`set_attr` uses to dispatch str / int / float / bool / bytes. On
heavily-instrumented spans (10+ attrs per request) this saves
~40 `isinstance` calls per request.

```python
span.set_attr_str("http.method", request.method)  # known str
span.set_attr_int("http.status_code", response.status)  # known int
span.set_attr_float("db.query_ms", elapsed_ms)  # known float
span.set_attr_bool("cache.hit", True)  # encodes as "true"

span.set_attr("feature.flag", some_user_value)  # polymorphic, use generic
```

`_attach_http_attrs` in `TelemetryMiddleware` uses the fast-paths
for the HTTP semantic attributes, which is where most of the
recorded-span overhead lives. User code is free to mix the generic
and fast-path forms — they produce identical on-the-wire output.

### Long debug payloads — use the logger

For anything that won't fit in 128 bytes, use
`hyperdjango.logging.logger` with trace correlation. Logs flow
through the full structured-logging stack (ConsoleSink, JsonSink,
FileSink, AsyncSink, etc.) and the JSON sink auto-promotes
`trace_id` / `span_id` / `trace_flags` to top-level fields so log
aggregators can join logs to traces with
zero extra mapping config.

**Every log emission inside an active span is automatically
correlated** — `configure_from_settings()` installs a
global `logger.patch()` that reads the active `SpanContext` and
injects `trace_id` / `span_id` / `trace_flags` into the record's
`extra` dict at emission time. You don't need to wrap the logger
explicitly:

```python
from hyperdjango.logging import logger

# TelemetryMiddleware has wrapped the request → a span is active.
logger.error(
    "payment gateway returned non-2xx",
    status=response.status,
    body=response.text[:5000],
    headers=dict(response.headers),
)
# JSON sink output now carries {"trace_id": "...", "span_id": "...", ...}
```

The auto-correlation patcher is enabled by default whenever
`TELEMETRY_ENABLED=True`. To opt out (e.g., if you're composing
your own correlation logic), set
`TELEMETRY_AUTO_LOG_CORRELATION=False` in settings. The patcher:

- is a **no-op** when no span is active (safe at module-load time)
- uses **first-write-wins** for collisions — your own `bind()` /
  `contextualize()` values are never overwritten
- **chains** with any existing `core.patcher` — the user patcher
  runs first, the auto-correlator runs last

The older `bind_trace_context(logger)` helper is still available
and is still the right choice for code paths that run **before**
`configure_from_settings()` (e.g., early boot) or for explicit
one-off correlation outside a traced request:

```python
from hyperdjango.telemetry import bind_trace_context

log = bind_trace_context(logger)
log.warning("something happened outside a request")
```

The JSON sink in `hyperdjango/logging/_sinks.py` auto-promotes
`trace_id` / `span_id` / `trace_flags` to top-level fields, so log
aggregators join logs to traces by
`trace_id` with zero extra mapping config.

### Span events

HyperDjango supports **span events** — timestamped
sub-events packed into a 128-byte per-slot arena. Each event has a
name and a nanosecond timestamp captured at call time:

```python
with tracer.start_span("process_order") as span:
    span.add_event("payment_started")
    result = await charge_card(order)
    span.add_event("payment_completed")
    await send_confirmation_email(order)
    span.add_event("email_queued")
```

Events appear in the drained span dict under `"events"` as a list
matching the OpenTelemetry JSON event schema:

```json
{
  "events": [
    { "name": "payment_started", "time_unix_nano": 1700000000001000000 },
    { "name": "payment_completed", "time_unix_nano": 1700000000003000000 },
    { "name": "email_queued", "time_unix_nano": 1700000000004000000 }
  ]
}
```

**Arena budget:** each event uses `9 + len(name)` bytes (8-byte
timestamp + 1-byte name_len + name). The 128-byte arena holds 4
events with 22-char names, or up to 13 events with 1-char names.
Overflow drops silently (same discipline as attributes — span
recording must never throw on the request path).

**When to use events vs child spans vs logs:**

| Scenario                                       | Use                                            |
| ---------------------------------------------- | ---------------------------------------------- |
| Short timestamp marker ("cache miss", "retry") | `span.add_event("cache_miss")`                 |
| Operation with its own duration + attributes   | child span via `tracer.start_span("sub_work")` |
| Long debug payload (stack trace, request body) | `logger.error(...)` with auto-correlation      |

Events have zero Python-side overhead when the span is a `NoopSpan`
(unsampled path) — `add_event` returns immediately.

## Sampling policies

```python
from hyperdjango.telemetry import AlwaysSample, NeverSample, RatioSample, ParentBased

AlwaysSample()  # record every span (development)
NeverSample()  # zero span records (but trace_id still propagates!)
RatioSample(0.01)  # deterministic 1% head sampling via trace_id hash
ParentBased(root=RatioSample(0.05))  # inherit parent decision; fall through to root
```

`ParentBased` is the recommended production default — it guarantees
that all spans in a single trace are sampled consistently, so you
never end up with orphan child spans in the UI.

`RatioSample` uses the low 32 bits of `trace_id` as the hash input,
so the decision is **deterministic for a given trace** (same trace
→ same decision on every node in the system).

## Sinks — Prometheus / Stdout / InMemory / custom

Sinks implement the `TelemetrySink` Protocol:

```python
@runtime_checkable
class TelemetrySink(Protocol):
    def export_metrics(self, prometheus_text: bytes) -> None: ...
    def export_spans(self, spans: list[dict]) -> None: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...
```

Four built-ins:

| Sink             | Purpose                               | Span export | Metric export      |
| ---------------- | ------------------------------------- | ----------- | ------------------ |
| `PrometheusSink` | Pull-based `/metrics` HTTP handler    | No-op       | Caches last scrape |
| `StdoutSink`     | JSON lines + fenced Prometheus blocks | Yes         | Yes                |
| `InMemorySink`   | In-process ring for tests             | Yes         | Yes (history)      |
| User adapter     | OTLP-compatible / custom backend      | depends     | depends            |

### PrometheusSink

```python
prom = PrometheusSink()
app.use(TelemetryMiddleware(sinks=[prom]))
app.mount_metrics(prom.handler)  # the one /metrics, below
```

On every drain interval the middleware calls
`prom.export_metrics(text)` with the latest exposition bytes. The
HTTP handler serves those bytes directly — no per-scrape
serialization cost. If no drain has happened yet, the handler
falls back to computing the text live.

### The one `/metrics` — `app.mount_metrics`

Every service serves its exposition through `app.mount_metrics(handler,
permission=, identities=)`, one route under one rule
(`hyperdjango.telemetry.scrape`): the `TELEMETRY_SCRAPE_TOKEN` presented as
`Authorization: Scrape <token>`, optionally an RBAC permission holder or an
admitted service identity, and with no token configured only a `DEBUG`
process. Everything else is the unified 404, counted in
`hyperdjango_telemetry_scrapes_refused_total{reason}`. The rule, the
Prometheus configuration and the refused-scrape audit are on the operator
page: [Metrics → The scrape rule](metrics.md#the-scrape-rule).

### StdoutSink

```python
sink = StdoutSink()  # default: sys.stdout
sink = StdoutSink(span_prefix="SPAN ")  # prepend each JSON line
sink = StdoutSink(include_metrics=False)  # suppress metrics, spans only
```

Each span is emitted as one JSON line. Metric scrapes are framed
with `# HYPER_METRICS_BEGIN` / `# HYPER_METRICS_END` markers so
log aggregators can trivially extract them.

### InMemorySink

The canonical test sink. Thread-safe, FIFO-bounded, with read
properties that return snapshot copies:

```python
sink = InMemorySink(max_spans=10_000, max_metric_scrapes=64)
# ...run test...
mw.drain_now()

assert len(sink.spans) == 3
assert sink.spans[0]["name"] == "GET /books"
assert b"hyperdjango_http_requests_total" in sink.latest_metrics
```

### Custom adapter

Implement four methods, pass it in:

```python
class CustomSink:
    def export_metrics(self, prometheus_text: bytes) -> None:
        # push to your backend
        ...

    def export_spans(self, spans: list[dict]) -> None:
        # convert to your span format + POST
        ...

    def flush(self) -> None: ...
    def close(self) -> None: ...


app.use(TelemetryMiddleware(sinks=[CustomSink()]))
```

No inheritance required — the Protocol is `runtime_checkable`, so
`isinstance(sink, TelemetrySink)` works for duck-typed sinks.

## Middleware + background drain

`TelemetryMiddleware` does two things:

1. **Wraps every request in a span** — starts the span on entry,
   attaches HTTP attributes (`http.method`, `http.route`,
   `http.status_code`, `net.peer.ip`, `http.user_agent`), records
   exception status, propagates the active trace-context via
   outbound `traceparent` header on success.
2. **Runs a daemon thread** — every `drain_interval_seconds`
   (default 1.0) it calls `_span_drain()` on the native ring and
   fans the spans + Prometheus scrape text out to every sink.
   Broken sinks don't starve healthy ones (errors are logged to
   stderr and isolated).

Per-request emission:

```
hyperdjango_http_requests_total{method="GET", status="200", tenant_kind="org"}  1
hyperdjango_http_requests_total{method="POST", status="500", tenant_kind="none"} 1
hyperdjango_http_request_duration_seconds_bucket{method="GET", tenant_kind="org", le="0.005"}  7
hyperdjango_http_request_duration_seconds_bucket{method="GET", tenant_kind="org", le="0.01"}   8
hyperdjango_db_queries_total                                              42
hyperdjango_db_query_duration_seconds_bucket{kind="select", le="0.001"}   38
hyperdjango_db_slow_queries_total{kind="update"}                           2
```

Zero-cost when disabled: if `is_enabled()` returns False, the
middleware is a pure passthrough — one bool check and `await
call_next(request)`.

### Shutdown

Always register the shutdown hook so the drain thread exits
cleanly and the final span batch is flushed:

```python
middleware = TelemetryMiddleware(...)
app.use(middleware)
app.on_shutdown(middleware.shutdown, after_task_drain=True)  # ← important
```

`shutdown()` is idempotent. It stops the drain loop, runs one
final drain, then calls `flush()` + `close()` on every sink.

### Periodic samplers — pushing external state into metrics

Some sources of truth live outside the Python state-update path —
pg.zig pool counters owned by Zig under a mutex, async task queue
depths, WebSocket connection counts, cache eviction tallies. These
can't be bumped from a per-request hot path because the state is
owned by a background thread or the native layer.

The `register_sampler(fn)` hook lets subsystems push a snapshot
into Prometheus gauges once per drain tick:

```python
from hyperdjango.telemetry import Gauge, register_sampler
from hyperdjango._hyperdjango_native import _db_pool_stats

_pool_waiters = Gauge(
    "myapp_pool_waiters",
    "Threads currently blocked waiting for a pool connection.",
)
_pool_in_use = Gauge(
    "myapp_pool_in_use_connections",
    "Currently-pinned pool connections.",
)


def _sample_pool_gauges() -> None:
    """Pull the latest pool stats into the Gauges.

    Called by the drain worker every TELEMETRY_DRAIN_INTERVAL_SECONDS
    seconds. Must be cheap — it runs on the drain thread, not on
    the request path.
    """
    stats = _db_pool_stats(pool_handle)
    _pool_waiters.set(int(stats.get("waiters", 0)))
    _pool_in_use.set(int(stats.get("in_use", 0)))


register_sampler(_sample_pool_gauges)
```

Contract:

- Samplers are invoked **once per drain tick** (default every
  1.0 s, tunable via `TELEMETRY_DRAIN_INTERVAL_SECONDS`).
- **Errors are isolated per sampler** — one broken sampler never
  starves the others or crashes the drain thread. Exceptions are
  collected and printed to stderr with the offending function
  name, matching the sink-error channel.
- Registration is **idempotent by identity** — the same function
  registered twice is deduped, so module-level singletons are
  the expected pattern.
- Samplers must be **cheap** — they run on the drain thread
  before the Prometheus exposition is generated, so a slow
  sampler delays every scrape.

Reference implementation: `_sample_pool_gauges` in
`hyperdjango/database.py`, which skips the default pool silently
when no `Database` has been instantiated (so telemetry boot
doesn't trigger DB pool creation) and then walks every other pool
registered with `register_pool_for_sampling(alias, db)` — what
`ConnectionManager` calls for each configured alias, so replica
pools are visible rather than dark. Every pool reports through the
same seven series, distinguished by a `pool` label carrying its
alias (`hyperdjango_pool_waiters{pool="replica"}`, the module-global
pool as `pool="default"`), so `max by (pool)` works across all of
them. Those are `telemetry.metrics.GaugeVec` — a labelled gauge in
the native registry, one `# TYPE` line and one sample per
combination. Use it for a small, fixed, code- or
settings-declared dimension, never for data: `CounterVec`'s
cardinality rule applies unchanged.

### Scrape-time collectors: metrics that are queries

A sampler runs every drain tick, whether anyone scrapes or not. That is wrong
for a value that is a QUERY over durable state: the jobs in each state, rows
past a deadline, a table's size. Register a collector instead. It is evaluated
when the Prometheus sink is scraped:

```python
from hyperdjango.telemetry import Collector, MetricFamily, Sample, register_collector


async def job_states() -> tuple[MetricFamily, ...]:
    rows = await db.query("SELECT queue, state, count(*) AS n FROM jobs GROUP BY 1, 2")
    return (
        MetricFamily(
            name="myapp_jobs_by_state",
            help="Jobs per queue and state.",
            type="gauge",
            samples=tuple(
                Sample((("queue", r["queue"]), ("state", r["state"])), r["n"])
                for r in rows
            ),
        ),
    )


register_collector(
    Collector("job_states", job_states, timeout_seconds=5, ttl_seconds=10)
)
```

Contract:

- Each collector's families are rendered after the registry's own series, with
  HELP and TYPE lines and escaped label values.
- A collector is evaluated **at most once per `ttl` seconds**, and concurrent
  scrapes that find it stale **share one evaluation**. That holds across the
  native server's per-thread event loops, so a scrape storm is one query.
- A collector that raises or outlasts its `timeout` **contributes no series**
  (a stale value served as current would mislead) and is counted in
  `hyperdjango_telemetry_collector_errors_total{collector, reason=error|timeout}`.
  The scrape still succeeds, the other collectors still answer, and the
  failure is not cached.
- Collectors run concurrently, so a slow one delays a scrape by its own bound,
  never by the sum.
- A second collector of one name is refused (`replace=True` replaces it).

`scripts/test_telemetry_collectors.py` holds every point.

## Watching the exporter itself

Every other series is conditional on the drain worker being alive,
so the worker reports on itself:

| Series                                      | What it says                                                                     |
| ------------------------------------------- | -------------------------------------------------------------------------------- |
| `hyperdjango_telemetry_drain_ticks_total`   | Completed drain cycles. Flat with live traffic = stalled exporter                |
| `hyperdjango_telemetry_last_drain_unixtime` | When the last cycle finished                                                     |
| `hyperdjango_telemetry_drain_age_seconds`   | Seconds since — recomputed at scrape time, so it climbs while the worker is dead |
| `hyperdjango_telemetry_drain_workers_live`  | Live drain threads, against `_drain_workers_total`                               |
| `hyperdjango_telemetry_sink_errors_total`   | Drain / sink / sampler failures by sink type and operation                       |
| `hyperdjango_telemetry_spans_dropped_total` | Spans that were SAMPLED and then lost (`reason="ring_full"`)                     |
| `hyperdjango_telemetry_span_ring_capacity`  | The headroom those drops happened against                                        |

`PrometheusSink.handler` answers **503** once the exporter has gone
`TELEMETRY_DRAIN_STALE_INTERVALS` intervals without completing a
cycle, and recomputes the exposition rather than serving a cache
older than two intervals. A frozen 200 is indistinguishable from a
healthy process with no traffic; a 503 sets `up == 0` and trips the
scrape-failure alert every Prometheus deployment already has. An app
that mounts the sink without the middleware has no drain worker
registered and is never stale, so that wiring keeps answering 200.

Unsampled spans are deliberately NOT counted as drops: they are
policy, not loss, and counting them would put an FFI call on the
unsampled path, which is the production hot path at the default
ratio.

`hyper doctor --category observability` checks the same ground from
outside: telemetry on, a sink configured, `/metrics` reachable (it
probes a running server and reports the 503 as a failure), an audit
log installed, a request logger installed, a span ring big enough for
one drain interval, and the stdlib logging bridge active.

The audit-log and request-log checks read their answer from the
running server's own scrape, through
`hyperdjango_security_log_configured` and
`hyperdjango_request_log_configured`. Both are facts about a process —
whether it called `set_security_log`, whether it built an
`AccessLogMiddleware` — that a doctor process cannot reach by reading
settings.

`hyper doctor --category security` reads a third of the same kind.
`hyperdjango_security_middleware_configured{kind}` carries one sample
per security middleware the platform ships — `security_headers`, `csrf`
and `cors` — set to 1 or 0 by the startup sequence both serving paths
run, from the stack the application actually composed. The
`security/middleware` check names what is absent and what its absence
costs, and reports SKIP rather than a verdict when no server answers.
The scrape itself is fetched at most once per doctor run by whichever
check asks first (`hyperdjango/doctor/_scrape.py`), so a check's
category no longer decides whether it can see one.

The logging package publishes the second one without importing
telemetry. It cannot: `telemetry/setup.py` logs through the platform
logger, so telemetry imports logging during its own bootstrap and the
dependency runs one way. Instead the logging package owns the fact and
telemetry subscribes — `register_request_log_observer(fn)` calls `fn`
once with the current state and again whenever it changes, so neither
construction order loses the signal. Use the same hook for anything
else logging learns that an exporter should publish.

## The tenant a request ran under

Every signal a tenanted request produces names its tenant:

| Store  | What it carries                                     |
| ------ | --------------------------------------------------- |
| Span   | `tenant.id` (the id) and `tenant.kind`              |
| Log    | `tenant_id` and `tenant_kind` in the record's extra |
| Metric | a `tenant_kind` LABEL — never the id                |

The split is the cardinality rule. Traces and logs are built for one
value per tenant; a metric registry is not, and a series per tenant is
what makes an exposition fall over first. `tenant_kind` is the tenancy
layer's closed kind enum — `tenant`, `org`, `team`, `project` — plus
`none` for untenanted traffic, so `sum without (tenant_kind)` still
recovers the total. It answers "is organization-scoped traffic failing
while the rest is fine"; "is Acme failing" is a trace or log query.

The tenancy layer pushes the fact:
`note_active_tenant(tenant_id, kind)`. Telemetry cannot read the
tenancy contextvar itself — `hyperdjango.tenancy` imports the security
log, which imports the metric facade, and an import back the other way
fails at import time — and even if it could, the read would find
nothing: the tenant resolver runs INSIDE the request span and resets its
contextvar as the chain unwinds, so an outer middleware sees it unset
before the resolver runs and unset again after it returns. Pushing at
the moment the context is established is the only point at which both
the span and the tenant exist.

Call `note_active_tenant` from any custom resolver that establishes a
tenant outside `TenantMiddleware`. The 128-byte span attribute budget is
shared, so a very long `http.user_agent` can crowd the tenant
attributes out of a span; the log field is unbounded and always lands.

## W3C trace-context propagation

Across a queue the trace is carried by the platform: a job enqueued
inside a span stores the span's `traceparent` in its admin data
(`trace`), a deadline scheduled inside one stores it on its row, and the
worker and the sweeper run the work as that span's child — a span named
`job <Class>` or `deadline <kind>`, the sampling decision inherited. So a
page's message, an outbound call or an escalation step is part of the
request's trace that caused it. `carried()` / `continue_in(ctx, value)`
(`hyperdjango.telemetry`) are the two halves for a queue of your own.

Outbound requests carry the trace too. Every request the platform sends gets
a `traceparent` naming the span that caused it, through
`telemetry.carry.with_traceparent(headers, traceparent=None)`. That covers
outbound calls and SNS (`outbound.request`), webhook deliveries, and
`ServiceClient.request` / `request_raw`. A `traceparent` the caller set
itself is kept. The service client takes `traceparent=` for a context a
queued row carried, and `""` sends none. The change feed stores the
publishing span on each record (`ChangeRecord.trace`), and the hub's post
sends that record's context rather than the drain's, however late the drain
runs.

Inbound `traceparent` header is parsed + installed as the parent
context before any local span starts. Outbound responses get a
`traceparent` header pointing at the current span so downstream
services can continue the trace.

```python
from hyperdjango.telemetry import parse_traceparent, format_traceparent

# Parse an inbound header
ctx = parse_traceparent(request.headers.get("traceparent"))
if ctx is not None:
    print(f"Inbound trace: {ctx.trace_id_high:016x}{ctx.trace_id_low:016x}")

# Format for outbound
outbound = format_traceparent(current_span().context)
client.get(url, headers={"traceparent": outbound})
```

`parse_traceparent()` is strict: wrong version, invalid hex, all-zero
reserved values, or malformed format all return `None` without
raising. `format_traceparent()` always emits version `00` + lowercase
hex per the W3C spec.

`tracestate` is supported via `parse_tracestate()` + `format_tracestate()` with the 32-entry + 256-byte-per-entry limits from the spec.

## Tests — assertions API

`TelemetryAssertions` gives you fluent assertions over an
`InMemorySink` buffer:

```python
from hyperdjango.telemetry import InMemorySink, TelemetryAssertions

sink = InMemorySink()
# ...drive the app...
mw.drain_now()
asserts = TelemetryAssertions(sink)

asserts.assert_span_count(3)
asserts.assert_has_span("GET /api/books")
asserts.assert_span_attr("GET /api/books", "http.status_code", "200")
asserts.assert_span_attr_contains("db.query", "sql", "FROM books")
asserts.assert_span_status("POST /fail", STATUS_ERROR)
asserts.assert_no_error_spans()
asserts.assert_span_chain(["GET /books", "db.query", "db.format"])

asserts.assert_metric_present("hyperdjango_http_requests_total")
asserts.assert_metric_has_label(
    "hyperdjango_http_requests_total",
    "method",
    "GET",
)
asserts.assert_metric_label_value(
    "hyperdjango_http_requests_total",
    {"method": "GET", "status": "200"},
    expected=1.0,
)
```

Every assertion raises `AssertionError` with a readable diff.

## Performance

Measured on M-class Apple Silicon, ReleaseFast.

| Operation                          | Cost     | Notes                       |
| ---------------------------------- | -------- | --------------------------- |
| `Counter.inc()` when disabled      | ~25 ns   | branch check only           |
| `Counter.inc()` enabled            | ~117 ns  | atomic RMW via FFI          |
| `CounterVec.inc_tuple()` enabled   | ~180 ns  | label join + atomic RMW     |
| `Histogram.observe()` enabled      | ~200 ns  | bucket find + atomic RMW    |
| `span_start()` + `end()` unsampled | ~75 ns   | flag check + FFI            |
| `span_start()` + `end()` sampled   | ~107 ns  | slot CAS + FFI              |
| `span_start()` + 3 attrs + `end()` | ~282 ns  | slot + 3 attr copies        |
| `span_drain(1000)` per call        | ~1 ms    | background thread only      |
| **Middleware floor — unsampled**   | ~4.25 μs | per-request middleware cost |
| **Middleware floor — sampled_01**  | ~5.25 μs | per-request middleware cost |
| **Middleware floor — sampled_100** | ~6.95 μs | per-request middleware cost |

At production request latencies the relative overhead shrinks
proportionally:

| Baseline (wall-clock)   | Overhead % | Where applicable           |
| ----------------------- | ---------- | -------------------------- |
| 100 μs (pure-CPU route) | 5-7%       | Benchmarks only            |
| 500 μs (fast cache hit) | 1.0-1.4%   | Static content, simple API |
| 1 ms (typical endpoint) | 0.5-0.7%   | Most production routes     |
| 5 ms (complex endpoint) | 0.10-0.14% | DB-heavy read endpoints    |
| 10 ms (slow endpoint)   | 0.05-0.07% | Multi-join writes          |

See `scripts/bench_telemetry_overhead.py` for the reproducible
bench — it checks both a percentage threshold (10% on the
artificial realistic shape) and an absolute ns floor (≤15 μs per
request) to catch regressions without false-positiving on
jitter-dominated microbench measurements.

## Settings reference

Every telemetry knob is a **first-class HyperDjango setting**. The
table below shows the canonical setting name (use this in
`settings.py`, `patch.dict(DEFAULTS, ...)`, and `get_setting(...)`)
and the matching `HYPER_*` env-var alias the conf loader honors.
Both pathways resolve to the same value via
`hyperdjango.conf.get_setting()`.

| Setting (canonical)               | Env-var alias                           | Default          | Meaning                                                               |
| --------------------------------- | --------------------------------------- | ---------------- | --------------------------------------------------------------------- |
| `TELEMETRY_ENABLED`               | `HYPER_TELEMETRY_ENABLED`               | `False`          | Master switch. Zero cost when False.                                  |
| `TELEMETRY_SERVICE_NAME`          | `HYPER_TELEMETRY_SERVICE_NAME`          | `hyperdjango`    | Default tracer name                                                   |
| `TELEMETRY_SAMPLE_RATIO`          | `HYPER_TELEMETRY_SAMPLE_RATIO`          | `0.01`           | Float 0.0 - 1.0, head sampling                                        |
| `TELEMETRY_DRAIN_INTERVAL_SECONDS`        | `HYPER_TELEMETRY_DRAIN_INTERVAL_SECONDS`        | `1.0`            | Seconds between background drain ticks                                |
| `TELEMETRY_EXTRACT_TRACEPARENT`   | `HYPER_TELEMETRY_EXTRACT_TRACEPARENT`   | `True`           | Honor inbound W3C header                                              |
| `TELEMETRY_SINKS`                 | `HYPER_TELEMETRY_SINKS`                 | `["prometheus"]` | List: any of `prometheus`, `stdout`, `memory`                         |
| `TELEMETRY_SPAN_RING_CAPACITY`    | `HYPER_TELEMETRY_SPAN_RING_CAPACITY`    | `16384`          | Slots in native span ring (power of 2, 256 - 16M)                     |
| `TELEMETRY_AUTO_LOG_CORRELATION`  | `HYPER_TELEMETRY_AUTO_LOG_CORRELATION`  | `True`           | Auto-inject `trace_id`/`span_id`/`trace_flags` into log records       |
| `TELEMETRY_DRAIN_STALE_INTERVALS` | `HYPER_TELEMETRY_DRAIN_STALE_INTERVALS` | `5`              | Drain intervals with no completed cycle before `/metrics` answers 503 |
| `TELEMETRY_SCRAPE_TOKEN` | `HYPER_TELEMETRY_SCRAPE_TOKEN` | `""` | The token a gated `/metrics` scrape presents (`Authorization: Scrape <token>`); the doctor's probe presents it too |
| `TELEMETRY_SCRAPE_TOKEN_FALLBACKS` | `HYPER_TELEMETRY_SCRAPE_TOKEN_FALLBACKS` | `[]` | Previous scrape tokens still served beside the current one, so a rotation has no gap ([Runbooks](runbooks.md#the-scrape-token)) |

Set them via whichever layer fits your deployment — Django
`settings.py`, `HYPER_*` env vars, `.env` files, or
`patch.dict(DEFAULTS, ...)` in tests. They're not "env-var-only"
flags; the env var alias is one of four resolution sources.

Resolution order (highest to lowest priority):

1. Django `settings.py` (when using the Django integration)
2. `HYPER_*` environment variable
3. `.env` file in project root
4. Framework `DEFAULTS`

### Tuning the span ring

The span ring is allocated once at startup with a fixed slot count.
Each slot is 384 bytes, so:

| Capacity | Memory | Use case                                   |
| -------- | ------ | ------------------------------------------ |
| 256      | 96 KB  | edge / embedded / unit-test fixtures       |
| 1024     | 384 KB | low-traffic dev environments               |
| 4096     | 1.5 MB | small production apps                      |
| 16384    | 6 MB   | **default** — most production apps         |
| 65536    | 24 MB  | high-throughput services (>100k spans/sec) |
| 262144   | 96 MB  | extreme burst headroom                     |

The ring is filled by producers in round-robin order. When a slot
that's still `complete` (not yet drained) is hit on the next wrap,
the producer drops the span and increments `dropped_count`. So the
right capacity is roughly:

```
capacity ≈ peak_spans_per_second × drain_interval × safety_factor (1.5-2.0)
```

For a service producing 10k spans/sec at the default 1-second drain
interval, 16384 gives ~1.6 seconds of burst headroom — plenty.

**Set the capacity:**

- Via env var: `HYPER_TELEMETRY_SPAN_RING_CAPACITY=65536`
- Via Python: `from hyperdjango._hyperdjango_native import _span_configure; _span_configure(65536)` BEFORE the first span

Capacity must be a power of 2 (the slot index uses an AND mask
instead of modulo). The configure call rejects non-powers-of-2 with
`ValueError`. After the first span has been recorded the ring is
locked — `_span_configure` raises `RuntimeError` because resizing
a live ring would dangle in-flight handles.

**Validation order guarantee**: input is always validated FIRST,
regardless of init state. So a typo'd setting (e.g.
`HYPER_TELEMETRY_SPAN_RING_CAPACITY=1023` — not a power of 2)
always raises `ValueError` even if the ring is already operational,
not the more confusing `RuntimeError("already initialized")`.

**Operational state**:

- `_span_capacity()` returns the live capacity (after successful
  init) OR the configured/intended capacity (before init OR after
  failed init).
- `_span_is_operational()` returns `True` only if the ring is
  allocated and recording. `False` before first use AND after a
  failed init (e.g. OOM on a giant capacity). Producers fall back
  to dropping every span when False.
- `_span_dropped_count()` returns the cumulative drop counter —
  spans that were SAMPLED and then had nowhere to go, because the
  ring was full or because init failed. Spans the sampler declined
  are not in it: at the default 1 % ratio they would be 99 % of the
  number and would bury the signal it exists to give. Alert on this
  in your monitoring if it grows unexpectedly.

**Failed-init recovery**: if the first allocation fails (OOM), a
subsequent `_span_configure(smaller_value)` rolls back the
init-attempted flag and lets the next span retry allocation. This
is the only case where `configure()` is allowed after init has
been attempted; the ring must be non-operational.

All settings also go through `hyperdjango.conf.SETTING_DEFINITIONS`
— see `test_settings.py` for the validation rules.

## Example: bookstore_api

A full working example lives in `services/bookstore_api/app.py`. Telemetry is
two lines: the settings build and register the middleware, and the gated scrape
route serves the Prometheus sink.

```python
from hyperdjango import HyperApp
from hyperdjango.telemetry import configure_from_settings

app = HyperApp("Bookstore API")

_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    app.mount_metrics(_telemetry.prometheus_sink.handler)
```

`configure_from_settings` returns `None` when `TELEMETRY_ENABLED` is off, and
otherwise registers the `TelemetryMiddleware` and its shutdown hook on `app`.
`debug_defaults=True` turns telemetry on and samples every request when the app
runs in DEBUG; an operator's `TELEMETRY_ENABLED` / `TELEMETRY_SAMPLE_RATIO`
still wins, and with DEBUG off nothing changes. To switch telemetry off for a
run, set `HYPER_TELEMETRY_ENABLED=false`.

Run the example (`uv run hyper service run bookstore_api`), hit a few
endpoints, then scrape `/metrics` (presenting `TELEMETRY_SCRAPE_TOKEN` as `Authorization: Scrape <token>`
when one is set, see [metrics.md](metrics.md)) to see the full Prometheus
exposition including the auto-emitted `hyperdjango_http_*` +
`hyperdjango_db_*` series.

## FAQ

**Q: Does this replace `PerformanceMiddleware`?**
No. `PerformanceMiddleware` is a dashboard-focused debug tool
(slow query log, N+1 detection, `/debug/performance`).
`TelemetryMiddleware` is a production metrics + tracing pipeline.
They coexist fine — bookstore_api uses both.

**Q: Can I use protobuf / OTLP?**
OTLP, yes: the built-in `otlp` sink (`TELEMETRY_SINKS`, see "OTLP span
export" below) sends span batches to any OTLP/HTTP collector in the JSON
encoding. Protobuf, no: the framework never touches it — span batches are
always `list[dict]` in OpenTelemetry JSON shape, and a sink that wraps
`opentelemetry-exporter-otlp` is yours to write if you need the binary
encoding.

**Q: Do I need a separate trace collector?**
No, but you can. Point any OTLP-compatible SDK at your custom
sink. For dev / small-scale, `StdoutSink` + a log forwarder
is often enough.

**Q: What about trace sampling at multi-tenant scale?**
`RatioSample` is deterministic via the trace_id hash, so the
same trace is sampled consistently across every service. For
tenant-aware sampling, wrap `ParentBased` in your own policy
that inspects `current()` and varies the ratio per tenant.

**Q: Is telemetry safe under free-threading (3.15t)?**
Yes. Every native operation uses atomic RMW instructions.
ContextVar is per-thread / per-task. The span ring uses CAS for
slot state transitions. We run a 8-thread × 1000-iter fuzz
suite under free-threading in `test_span_ring_fuzz.py`.

**Q: How much memory does the span ring use?**
16384 slots × 384 bytes = 6 MB, allocated once at module load.
Each slot is a fixed-size `extern struct` — no per-span
allocations during normal operation. When the ring fills under
sustained load, `dropped_count` increments and the spans that found
no free slot are discarded (never memory exhaustion). Unsampled
spans never reach a slot and are not counted as drops.

## Production deployment — Prometheus end-to-end

### 1. Enable telemetry in your app

```python
# settings.py (Django integration)
TELEMETRY_ENABLED = True
TELEMETRY_SERVICE_NAME = "myapp"
TELEMETRY_SAMPLE_RATIO = 0.05  # 5% head sampling
TELEMETRY_SINKS = ["prometheus"]
TELEMETRY_SPAN_RING_CAPACITY = 32768  # 12 MB, for high-throughput services
```

Or via env vars (systemd, Docker, k8s):

```bash
HYPER_TELEMETRY_ENABLED=1
HYPER_TELEMETRY_SERVICE_NAME=myapp
HYPER_TELEMETRY_SAMPLE_RATIO=0.05
HYPER_TELEMETRY_SINKS=prometheus
HYPER_TELEMETRY_SPAN_RING_CAPACITY=32768
```

### 2. Prometheus scrape config

Add to `prometheus.yml`:

```yaml
scrape_configs:
  - job_name: "hyperdjango"
    scrape_interval: 15s
    metrics_path: /metrics
    static_configs:
      - targets:
          - "myapp.internal:8000"
        labels:
          service: myapp
          environment: production
    # If behind a load balancer, use service discovery instead:
    # dns_sd_configs:
    #   - names: ["_http._tcp.myapp.service.consul"]
```

### 3. Key series to monitor

The telemetry stack emits these series automatically when
`TELEMETRY_ENABLED=True`:

| Series                                         | Type         | Labels                      | What it measures                                 |
| ---------------------------------------------- | ------------ | --------------------------- | ------------------------------------------------ |
| `hyperdjango_http_requests_total`              | CounterVec   | method, status, tenant_kind | Request rate by HTTP method + status code        |
| `hyperdjango_http_request_duration_seconds`    | HistogramVec | method, tenant_kind         | Request latency distribution (p50/p95/p99)       |
| `hyperdjango_db_queries_total`                 | Counter      | —                           | Total DB queries across all endpoints            |
| `hyperdjango_db_query_duration_seconds`        | HistogramVec | kind                        | DB query latency distribution, by statement kind |
| `hyperdjango_db_slow_queries_total`            | CounterVec   | kind                        | Queries past the slow-query threshold, by kind   |
| `hyperdjango_query_cache_total`                | CounterVec   | result                      | Query-cache hit / miss / bypass                  |
| `hyperdjango_query_cache_invalidations_total`  | CounterVec   | scope                       | Invalidations by scope (table/row/all/shared)    |
| `hyperdjango_cache_operations_total`           | CounterVec   | backend, result             | Cache read outcomes — the hit rate               |
| `hyperdjango_cache_ops_total`                  | CounterVec   | backend, op                 | Cache operations by kind, LRU evictions included |
| `hyperdjango_rate_limit_hits_total`            | CounterVec   | backend                     | Rate-limit denials (RateLimitMiddleware)         |
| `hyperdjango_csrf_violations_total`            | CounterVec   | reason                      | CSRF token failures (missing/mismatch)           |
| `hyperdjango_idempotency_total`                | CounterVec   | result                      | Idempotency-Key outcomes (stored/replayed/...)   |
| `hyperdjango_session_auth_total`               | CounterVec   | result                      | Session auth outcomes (ok/no_cookie/invalid/...) |
| `hyperdjango_guard_denials_total`              | CounterVec   | reason                      | HyperGuard access denials by reason              |
| `hyperdjango_template_renders_total`           | Counter      | —                           | Template render count                            |
| `hyperdjango_template_render_duration_seconds` | Histogram    | —                           | Template render latency                          |
| `hyperdjango_template_cache_hits_total`        | Counter      | —                           | Renders served from an already-compiled template |
| `hyperdjango_template_cache_misses_total`      | Counter      | —                           | Lookups that had to load or compile a template   |
| `hyperdjango_dataloader_loads_total`           | CounterVec   | result                      | DataLoader hit/miss rate                         |
| `hyperdjango_dataloader_batch_size`            | Histogram    | —                           | DataLoader batch size distribution               |
| `hyperdjango_admin_actions_total`              | CounterVec   | model, action               | Admin write actions (add/change/delete)          |
| `hyperdjango_pool_total_connections`           | GaugeVec     | pool                        | Configured pool size                             |
| `hyperdjango_pool_in_use_connections`          | GaugeVec     | pool                        | Currently-pinned connections                     |
| `hyperdjango_pool_waiters`                     | GaugeVec     | pool                        | Threads blocked waiting for connections          |

### 4. Dashboard panel queries (PromQL)

**HTTP RPS by status (top panel):**

```
rate(hyperdjango_http_requests_total{service="myapp"}[5m])
```

Legend: `{{method}} {{status}}`

**Request latency p50/p95/p99:**

```
histogram_quantile(0.50, rate(hyperdjango_http_request_duration_seconds_bucket{service="myapp"}[5m]))
histogram_quantile(0.95, rate(hyperdjango_http_request_duration_seconds_bucket{service="myapp"}[5m]))
histogram_quantile(0.99, rate(hyperdjango_http_request_duration_seconds_bucket{service="myapp"}[5m]))
```

**DB query rate:**

```
rate(hyperdjango_db_queries_total{service="myapp"}[5m])
```

**Pool saturation (early warning):**

```
hyperdjango_pool_waiters{service="myapp"}
hyperdjango_pool_in_use_connections{service="myapp"} / hyperdjango_pool_total_connections{service="myapp"}
```

**Error rate:**

```
sum(rate(hyperdjango_http_requests_total{service="myapp", status=~"5.."}[5m]))
  /
sum(rate(hyperdjango_http_requests_total{service="myapp"}[5m]))
```

### 5. Alerting rules

```yaml
# prometheus_rules.yml
groups:
  - name: hyperdjango
    rules:
      # 5xx error rate > 5% over 5 minutes
      - alert: HighErrorRate
        expr: |
          sum(rate(hyperdjango_http_requests_total{status=~"5.."}[5m]))
          / sum(rate(hyperdjango_http_requests_total[5m]))
          > 0.05
        for: 5m
        labels:
          severity: critical
        annotations:
          summary: "High 5xx error rate ({{ $value | humanizePercentage }})"

      # p99 latency > 2 seconds
      - alert: HighLatency
        expr: |
          histogram_quantile(0.99, rate(hyperdjango_http_request_duration_seconds_bucket[5m]))
          > 2.0
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "p99 latency above 2s ({{ $value | humanizeDuration }})"

      # Pool saturation — threads waiting for connections
      - alert: PoolSaturation
        expr: hyperdjango_pool_waiters > 0
        for: 1m
        labels:
          severity: warning
        annotations:
          summary: "{{ $value }} threads waiting for DB pool connections"

      # Rate limiting firing — potential abuse or misconfiguration
      - alert: RateLimitSpike
        expr: rate(hyperdjango_rate_limit_hits_total[5m]) > 10
        for: 5m
        labels:
          severity: info
        annotations:
          summary: "Rate limiter triggering at {{ $value | humanize }}/s"
```

### 6. systemd unit example

```ini
# /etc/systemd/system/myapp.service
[Unit]
Description=MyApp (HyperDjango)
After=postgresql.service

[Service]
User=myapp
WorkingDirectory=/opt/myapp
ExecStart=/opt/myapp/.venv/bin/python -m hyperdjango.cli run --app app:app --prod
Environment=HYPER_TELEMETRY_ENABLED=1
Environment=HYPER_TELEMETRY_SERVICE_NAME=myapp
Environment=HYPER_TELEMETRY_SAMPLE_RATIO=0.05
# DATABASE_URL and HYPER_SECRET_KEY carry credentials, so they go in a 0600
# EnvironmentFile — a unit under /etc/systemd/system is world-readable.
EnvironmentFile=/etc/hyperdjango/myapp.env
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

### 7. Kubernetes ConfigMap + Deployment

```yaml
# configmap.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: myapp-config
data:
  HYPER_TELEMETRY_ENABLED: "1"
  HYPER_TELEMETRY_SERVICE_NAME: "myapp"
  HYPER_TELEMETRY_SAMPLE_RATIO: "0.05"
  HYPER_TELEMETRY_SPAN_RING_CAPACITY: "32768"
---
# deployment.yaml (relevant snippet)
apiVersion: apps/v1
kind: Deployment
spec:
  template:
    metadata:
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "8000"
        prometheus.io/path: "/metrics"
    spec:
      containers:
        - name: myapp
          envFrom:
            - configMapRef:
                name: myapp-config
          ports:
            - containerPort: 8000
              name: http
```

### 8. OTLP span export (optional)

For distributed tracing via any OTLP/HTTP backend, attach the built-in
`otlp` sink by name and point it at the collector:

```bash
HYPER_TELEMETRY_SINKS='["prometheus", "otlp"]'
HYPER_TELEMETRY_OTLP_ENDPOINT=http://collector.internal:4318
HYPER_TELEMETRY_OTLP_HEADERS="x-api-key=..."   # name=value,name=value
HYPER_TELEMETRY_SERVICE_NAME=myapp              # the resource's service.name
```

`configure_from_settings(app)` then builds
`hyperdjango.telemetry.sinks.OTLPSpanSink` beside the Prometheus sink: each
drained batch is one `POST /v1/traces` in OTLP/HTTP JSON (no protobuf
dependency). Delivery is best effort and never raises into the drain thread;
a collector that stops answering is logged once (and once when it answers
again), each failed batch counted in
`hyperdjango_telemetry_otlp_export_failures_total`. The headers usually carry a
credential and are never logged. `TELEMETRY_OTLP_TIMEOUT_SECONDS` (5 s) bounds each
batch.

---

_See also: `docs/TelemetryArchitecturePlan.md` for the original
design doc and `scripts/test_e2e_telemetry.py` for the end-to-end
integration test that exercises every feature described above._
