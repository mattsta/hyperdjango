# Deployment

Production deployment checklist and configuration for HyperDjango applications.

## Production Checklist

### 1. Install the native extension

An application that depends on the published package installs a **wheel**,
which already carries the compiled extension and its own OpenSSL: CPython 3.15
free-threaded (`uv init --python 3.15t`), then `uv add hyperdjango`. There is
nothing to build, and `uv run hyper-build` in such an install only reports what
it carries.

A deployment from a source checkout builds it: `uv run hyper-build` (ReleaseFast,
the default — never serve from `--debug`), which needs Zig 0.17+ and the
OpenSSL 3 development files on the build host.

Either way, check the target host before the first request:

```bash
uv run hyper doctor --category build
```

`build/native_extension` names the extension, the OpenSSL it runs on, the CPU
it was compiled for and its macOS minimum, and fails on an x86-64 host that
lacks x86-64-v3 for an extension compiled for it. The requirements, the three
builds, release wheels and what machines they run on are in
[Building and releasing](building.md).

### 2. Run in Production Mode

```python
app.run(host="0.0.0.0", port=8000, prod=True)
```

The `prod=True` flag:

- Validates configuration at startup (fails fast on misconfig)
- Installs SIGTERM/SIGINT handlers for graceful shutdown
- Disables debug error pages
- Checks for security headers middleware

### 3. Environment Configuration

```python
import os

app = HyperApp(
    "myapp",
    database=os.environ["DATABASE_URL"],
    templates="templates",
    static="static",
)
```

**Critical environment variables:**

| Variable        | Purpose                                |
| --------------- | -------------------------------------- |
| `DATABASE_URL`  | PostgreSQL connection string           |
| `SECRET_KEY`    | CSRF token signing, session encryption |
| `ALLOWED_HOSTS` | Accepted Host header values            |
| `PORT`          | Server port (default 8000)             |

### 4. Security Middleware

Always enable in production:

```python
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
    CSRFMiddleware,
    SecurityHeadersMiddleware,
)

app.use(
    SecurityHeadersMiddleware(
        hsts=True,
        hsts_max_age=31536000,
        frame_options="DENY",
        content_type_nosniff=True,
        referrer_policy="strict-origin-when-cross-origin",
    )
)
app.use(CORSMiddleware(origins=["https://yourdomain.com"]))
app.use(CSRFMiddleware(secret=os.environ["SECRET_KEY"]))
```

### 5. Database Connection Pool

```python
app = HyperApp("myapp", database="postgres://user:pass@host/db")
```

```bash
HYPER_QUERY_TIMEOUT_MS=30000      # statement timeout, milliseconds
HYPER_CONNECT_TIMEOUT_MS=10000    # one connect's whole budget, shared by a host list
```

Pool size and timeouts are settings, not URL parameters: the driver refuses a
URL query parameter it does not honour (`pool_size`, `connect_timeout`, …) by
name rather than ignoring it.

Leave `POOL_SIZE` unset. The serving pool is derived from the worker count —
each native worker thread keeps one connection for its life, so the pool is
the workers plus 8 of headroom plus the off-loop executor's slots, never below
32 — and a smaller explicit size makes statements fail with `Pool undersized`.
What to size is the sum across processes against PostgreSQL's
`max_connections`: lower `THREAD_POOL_SIZE` when it does not fit, and the pool
follows ([Pool → How the pool is sized](pool.md#how-the-pool-is-sized)).
`hyper doctor`'s `config/pool_size_vs_thread_count` grades it. Every URL
parameter, TLS and failover: [Connecting to PostgreSQL](connecting.md).

### 6. Static Files

Collect and serve static files with content-hash fingerprinting:

```bash
uv run hyper collectstatic
```

```python
from hyperdjango.staticfiles import StaticFilesMiddleware

app.use(
    StaticFilesMiddleware(
        static_root="staticfiles",  # collectstatic output (production), served under STATIC_URL
        max_age=31536000,  # 1 year cache (fingerprinted files)
        immutable=True,  # Cache-Control: immutable
        gzip_min_size=1024,  # gzip responses at or above this size (0 disables)
    )
)
```

In production, serve static files from a CDN or reverse proxy (nginx) for best performance.

### 7. Logging

```python
from hyperdjango.logging import logger

# File logging with rotation
logger.add("app.log", rotation="100 MB", retention="30 days", compression="gz")

# JSON logging for log aggregators
logger.add("json")  # JSON lines on stderr

# Error-only file
logger.add("errors.log", level="ERROR")
```

### 8. Health Checks

```python
app.mount_health()
# GET /health  → liveness probe (always 200)
# GET /ready   → readiness probe (checks DB + custom checks)
```

`mount_health()` takes the two paths, not the checks:
`app.mount_health("/healthz", "/readyz")`. Readiness checks are registered one
at a time, each a callable returning `True` when healthy:

```python
app.add_health_check("cache", check_cache_connection)
app.add_health_check("queue", check_queue_connection)
```

The readiness route is the only thing that runs a check, so an application that
registers checks and never calls `mount_health()` is refused at startup with
`UnservedHealthCheckError` naming them — rather than booting with checks nobody
runs. Subsystems register checks of their own (`install_organizations` adds
"organizations", the mTLS wiring its terminator), so an application that
installs them mounts the probes too. Do not write a `/health` route by hand: it
answers liveness and leaves the service with no readiness at all.

#### What `/ready` checks

`GET /ready` answers `{"status": "ok"|"unhealthy", "checks": {name: "ok"|"unhealthy"|"error"}}`,
503 when any check is not `ok` (`error` means the check raised; the detail is
in the server log, never in the body). The names are the platform's, so an
operator reads the same name on every service:

| Check | Registered by | Not `ok` when | What to do |
| ----- | ------------- | ------------- | ---------- |
| `database` | `mount_health` itself, when the app has a database | `SELECT 1` fails | the database is down, unreachable or failing over: [database failover runbook](runbooks.md#database-failover) |
| `<queue>` (a job queue's name, e.g. `shop.receipts`) | `JobQueue.install(app)` / `EmbeddedWorkers.install(app)` | either half below is not running | read the two halves |
| `<queue>.workers` | the same | a worker thread on the queue died | the server log names the worker's exception; restart the process |
| `<queue>.housekeeping` | the same, when the queue runs a scheduler or monitor in-process | the housekeeping thread is dead, or no scheduler pass / monitor cycle succeeded within its stale window | `hyperdjango_jobs_housekeeping_pass_failures_total{pass}` and the log say which pass fails — usually the jobs database |
| `schema` | the job engine's front (`hyper jobs` web front, the PyJobby service) | a job engine table or function is missing from the jobs database | `uv run hyper jobs db setup` (or `hyper setup --app …`) |
| `channel_layer` | `ChannelLayer.install(app)` | a `PgChannelLayer`'s LISTEN connection is down (it publishes, but would hear nobody) | transient across a database restart; persistent means the listener cannot reconnect — [Channels](channels.md#cross-replica-readiness) |
| `deadline_sweeper` | `DeadlineSweeper.install(app)` | no sweep completed within `stale_after()` (at least 30 s, and three intervals) | `hyperdjango_deadlines_sweeps_failed_total` and the log; usually the database |
| `organizations` | `install_organizations(app, …)` | an organization table is missing, the role groups are not seeded, the plan registry is not bound, or the HTTP-requests meter is not declared | `uv run hyper setup --app module:app`, then `uv run hyper doctor --category orgs` |
| `mtls_terminator` (the `health_check_name` given) | the mTLS terminator wiring | the terminator thread died | the log names why; restart the process |

A pass run every N seconds on a thread of its own is a
`hyperdjango.periodic.PeriodicPass` (the deadline sweeper, the marketplace's
`book_job`, the meter flusher, the slow-query writer, the pool heartbeat's
thread); `PeriodicPass.install(app)` reports one under its `readiness` name,
and it is ready only while a pass succeeded within `stale_after()` (three
intervals, never under its floor) -- a runner whose every pass fails reads
not ready, not merely a thread that is alive. A failed pass is counted on the
runner's own counter (`hyperdjango_deadlines_sweeps_failed_total` for the
sweeper) and logged with its traceback.

An application adds its own with `app.add_health_check(name, fn)`; the bundled
task-queue service, for one, reports its in-process `TaskQueue.is_running` as
`task_queue` and its `TaskScheduler.is_running` as `scheduler` (the name
`task_queue` is reserved for the in-process task queue — no job queue may take
it).

### 9. Graceful Shutdown

HyperDjango handles SIGTERM and SIGINT automatically via a native Zig signal handler (no Python signal handler needed):

1. Signal handler writes to a self-pipe, waking the accept loop immediately
2. Stops accepting new connections, and tells long-lived responses to end:
   every open `Response.sse` stream sends a last `ended` event with data
   `{"reason": "shutdown"}` and a `retry` hint (`SSE_SHUTDOWN_RETRY_MS`,
   2000 ms by default) and closes, so the browser reconnects to a replica still
   serving (`hyperdjango.shutdown`); every open WebSocket gets a close frame
   with 1001 (going away) and is released once its client's close is read
   (the connection ends with FIN), or 2 s later if it does not answer; and
   every idle keep-alive connection is closed at once, in both connection
   models, never a request a worker is part-way through reading
3. Waits for in-flight requests and open WebSocket connections to complete
   (30 s native drain window) — the ordinary requests still finish; an ended
   stream, a closed WebSocket or an idle connection no longer holds the window
   open, and no connection is kept alive past its current response
4. Runs `@app.on_shutdown` hooks, drains background subsystems, disconnects pools
5. Removes PID file
6. Exits with code 0

Steps 4-6 only begin once the drain in step 3 returns, so anything that waits
for the whole shutdown has to allow for both. Generated systemd units set
`TimeoutStopSec` to the native drain window plus `SHUTDOWN_HOOK_BUDGET_SECONDS`
(15 s by default, so 45 s) — never to the drain window alone, which would send
SIGKILL at the exact moment the drain gives up, before a single `on_shutdown`
hook ran. Raise `SHUTDOWN_HOOK_BUDGET_SECONDS` if your hooks need longer and
regenerate the unit; see `docs/tuning.md`.

For container orchestrators (Kubernetes, ECS), set
`terminationGracePeriodSeconds` to the same total (45 by default).

## Running the job engine in production

Durable work (`hyperdjango.jobs`, [Jobs](jobs.md)) runs in one of two shapes,
and a deployment may mix them:

- **Embedded** — `JobQueue(app.db, name=...).install(app)`. The web processes
  staff the queue: workers start with the app, the scheduler and monitor run
  on one housekeeping thread per database in each process, readiness reports
  the queue under its own name (above), and the app's shutdown drains the
  workers within `JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS`. Nothing extra to run.
- **A dedicated fleet** — `hyper jobs worker` (and, if no web process runs
  housekeeping, `hyper jobs scheduler` and `hyper jobs monitor`) as processes
  of their own, for work too heavy or too slow to share the web processes.
  `hyper service install pyjobby` writes one systemd unit per declared process
  (`hyperdjango-pyjobby-<process>.service`).

What every shape needs:

- **The jobs database.** The `JOB_ENGINE_DATABASE_URL` setting
  (`HYPER_JOB_ENGINE_DATABASE_URL`) when the job tables live apart from the
  application's database; empty, the platform's `DATABASE_URL`. A `hyper jobs`
  command uses `--database` as given first. Bare `JOB_ENGINE_DATABASE_URL` in the
  environment is refused, naming the `HYPER_` spelling.
- **Pool room.** Each worker holds a connection while it runs a job, and the
  housekeeping thread has a small pool of its own: size the jobs database's
  `max_connections` for (web processes × pool size) + (worker processes ×
  `[worker] workers` per queue) + housekeeping.
- **The tables.** `hyper setup --app module:app` creates them with every other
  table (or `hyper jobs db setup` for a jobs database of its own) — once per
  deploy, never from a worker's start-up.
- **Health.** `hyper doctor --category jobs` (backlog, circuits, housekeeping,
  schedules nothing fires); `services/pyjobby/alerts/jobs.rules.yml` is the
  Prometheus rule file for the engine's series.

The engine's own operator guide — configuration, the worker settings,
partitions, isolation, retention, upgrades — is the
[job engine deployment guide](jobs/deployment-guide.md); running several web
and worker processes together is
[Production Scaling → Running several processes](production-scaling.md#running-several-processes).

## Reverse Proxy (nginx)

```nginx
upstream hyperdjango {
    server 127.0.0.1:8000;
}

server {
    listen 80;
    server_name yourdomain.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name yourdomain.com;

    ssl_certificate /etc/ssl/certs/yourdomain.pem;
    ssl_certificate_key /etc/ssl/private/yourdomain.key;

    # Static files (serve directly)
    location /static/ {
        alias /app/staticfiles/;
        expires 1y;
        add_header Cache-Control "public, immutable";
    }

    # Proxy to HyperDjango
    location / {
        proxy_pass http://hyperdjango;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # WebSocket
    location /ws/ {
        proxy_pass http://hyperdjango;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

## Docker

One image recipe, built from the wheel: no compiler, no Zig and no OpenSSL
development files in the image. It assumes the application is a uv project
created with `uv init --python 3.15t` (so `.python-version` pins the
free-threaded interpreter) that depends on `hyperdjango`, with `app.py`
defining `app`.

```dockerfile
# glibc 2.36 -- the wheels need 2.34 or newer. On x86-64 the host CPU must be
# x86-64-v3 (Haswell or newer); `hyper doctor --category build` says.
FROM debian:bookworm-slim

# ca-certificates: uv downloads the interpreter and the wheels over TLS.
# Add libgssapi-krb5-2 only if the database URL uses Kerberos (gssencmode):
# the driver loads it at the first connection that needs it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# The interpreter goes somewhere the unprivileged user can read it, not into
# root's home; the venv is copied, not linked, so the image is self-contained.
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
# .python-version pins 3.15t (free-threaded): the wheels are built for it only.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev

RUN useradd --system --home-dir /app --shell /usr/sbin/nologin appuser
USER appuser
ENV PATH="/app/.venv/bin:$PATH" \
    HYPER_DEBUG=false
# Never bake a signing key or a database password into an image layer: pass
# HYPER_SECRET_KEY and HYPER_DATABASE_URL at run time (`docker run -e`, a
# secrets manager, a mounted env file).
EXPOSE 8000

# No curl in a slim image; the venv's Python asks /health instead.
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

CMD ["hyper", "run", "--prod", "--host", "0.0.0.0", "--port", "8000", "--app", "app:app"]
```

`hyper run --prod` refuses to start without `HYPER_SECRET_KEY` and validates
the configuration first. Provision the schema from the same image before the
first start (`docker run --rm -e HYPER_DATABASE_URL=... <image> hyper setup
--app app:app`), and point the orchestrator's readiness probe at `/ready`
([What `/ready` checks](#what-ready-checks)). To build from a source checkout
instead, the image needs the build requirements
([Building and releasing](building.md#requirements)) — a builder stage with
Zig 0.17 and `libssl-dev` — and runs `uv run hyper-build` after `uv sync`.

## Server Management CLI

```bash
# Background daemon
hyper start --app app:app --port 8000 --prod
hyper stop --port 8000          # SIGTERM → drain → clean exit
hyper restart --app app:app     # stop + start
hyper status --port 8000        # PID check
```

PID file and log in `RUNTIME_DIR` (default `.hyper/run/`): `<port>.pid`, `<port>.log` — point it at `/run/hyper` (or similar) on a host.

## Systemd

### Bundled services: `hyper service install`

For anything under `services/`, do **not** hand-write a unit. `hyper service
install` derives the whole thing from the service registry — unit name,
description, port, `ExecStart`, working directory, companion dependencies and
the environment file (reusing the service's already-persisted secrets, so
seeded tokens keep verifying):

```bash
uv run hyper service install hypersecret --dry-run --enable --start   # inspect
sudo uv run hyper service install hypersecret --enable --start        # install
sudo systemctl stop hyperdjango.target                                # whole set
sudo uv run hyper service uninstall hypersecret                       # remove
```

It handles what a hand-written unit usually gets wrong: companions bound in both
directions (`Requires=`/`After=` on the parent, `PartOf=` on the companion), the
real PostgreSQL unit name detected on the host, a `pg_isready` `ExecStartPre`
gate because `After=` is not readiness, restart backoff that survives a
boot-time race, a per-service `SyslogIdentifier`, and a `hyperdjango.target`
grouping. Full reference: [Running the bundled
services](running-services.md#running-a-service-permanently-systemd-units).

### Automatic Unit File Generation (your own app)

`hyper systemd install` refuses to generate anything unless a real signing key
is configured. `HYPER_SECRET_KEY` (or the Django setting
`HYPERDJANGO_SECRET_KEY`) must hold at least 32 random characters — the same
rule the server applies at boot, `--prod` applies before it serves, and
`hyper doctor` reports on. There is no placeholder and no default: a key the
command invented would sign every session cookie, CSRF token, password-reset
link and API key on that deployment, and a unit installed on one starts
normally and looks fine. When the key is missing or too short the command
prints what to set and writes no file.

```bash
export HYPER_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Generate and install (run as root, or copies to current directory)
sudo hyper systemd install --app app:app --port 8000 --enable

# Manage
sudo systemctl status hyperdjango-myapp
sudo systemctl restart hyperdjango-myapp
sudo journalctl -u hyperdjango-myapp -f

# Remove
sudo hyper systemd uninstall
```

The unit is rendered by the same generator `hyper service install` uses
(`hyperdjango.services_systemd.render_unit`), so both commands install the same
hardening, the same detected PostgreSQL ordering and `pg_isready` readiness
gate, and a secrets file written by the platform's one env-file codec
(`hyperdjango.envfile`), which systemd reads back exactly as written -- a value
holding spaces, quotes or backslashes is double-quoted and escaped, and one no
line can carry (a newline) is refused by name. With no database URL
configured the secrets file carries no `DATABASE_URL` and the unit no database
dependency. The generated unit looks like this:

```ini
[Unit]
Description=HyperDjango — myapp
Documentation=https://hyperdjango.dev
Wants=network-online.target
After=network-online.target
# The PostgreSQL unit actually installed on the host (none for a remote
# database); After= orders start jobs, it is not readiness -- the
# ExecStartPre gate below is.
Wants=postgresql.service
After=postgresql.service
StartLimitIntervalSec=600
StartLimitBurst=30

[Service]
Type=exec
User=app
Group=app
WorkingDirectory=/opt/myapp
# Secrets live in a 0600 file, never inline: a unit under /etc/systemd/system
# is world-readable. The file holds HYPER_SECRET_KEY and DATABASE_URL — the
# names the framework actually reads; a bare SECRET_KEY= is never consulted.
EnvironmentFile=/etc/hyperdjango/hyperdjango-myapp.env
Environment="PYTHONPATH=/opt/myapp"
ExecStartPre=/usr/bin/env pg_isready --host=localhost --port=5432 --timeout=5
ExecStart=/opt/myapp/.venv/bin/python -m hyperdjango.cli run --host 0.0.0.0 --port 8000 --app app:app --prod
ExecStop=/bin/kill -TERM $MAINPID
KillSignal=SIGTERM
KillMode=mixed
TimeoutStopSec=45
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=hyperdjango-myapp
# No ExecReload: the native server handles SIGTERM/SIGINT only — there is no
# SIGHUP reload path, so these units are restart-only. `systemctl reload` fails
# loudly rather than pretending to have reloaded.

# Resource limits
LimitNOFILE=65536
LimitNPROC=4096

# Security hardening
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/opt/myapp
NoNewPrivileges=true
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
```

A unit installed this way is not part of `hyperdjango.target` (that target
groups the bundled services `hyper service install` installs beside it).

### Manual Installation

If not running as root, `hyper systemd install` writes the unit file and the
0600 secrets file to the current directory for manual installation:

```bash
hyper systemd install --app app:app --port 8000
sudo install -m600 -D hyperdjango-myapp.env /etc/hyperdjango/hyperdjango-myapp.env
sudo cp hyperdjango-myapp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hyperdjango-myapp
```

Both files are written only if the key check above passed, so there is never a
staged pair of files carrying a signing key nobody chose.

## Performance Tuning

### Database

- **Pool size**: leave it derived from the worker count; budget `max_connections` across processes instead
- **Statement timeout**: set `QUERY_TIMEOUT_MS` to catch runaway queries
- **Prepared statements**: Automatic caching — repeated queries skip Parse phase
- **Connection pipelining**: 5.7x faster for batch operations

### Server

- **Thread pool**: auto-sized from the machine's usable cores, floor 24,
  auto ceiling 512 (Zig HTTP server). `THREAD_POOL_SIZE` pins it; the
  resolved count is logged at startup and reported by `hyper doctor`. See
  "Worker pool sizing" in `docs/tuning.md`
- **Keep-alive**: Enabled by default, reduces connection overhead
- **Response buffering**: Native Zig response builder, zero-copy where possible

### Caching

```python
from hyperdjango.cache import LocMemCache
from hyperdjango.database_cache import DatabaseCache

# In-memory LRU cache for hot data
cache = LocMemCache(max_size=10000)

# PostgreSQL UNLOGGED table cache for shared data
cache = DatabaseCache(db, default_ttl=300)
```

### Monitoring

```python
from hyperdjango.performance import PerformanceMiddleware

app.use(
    PerformanceMiddleware(
        slow_query_threshold_ms=100,
        n_plus_one_threshold=5,  # repeats of one normalized query that flag an N+1
        dashboard_path="/debug/performance",
    )
)
# Dashboard at /debug/performance/
```

### Prometheus Metrics

```python
from hyperdjango.telemetry import configure_from_settings

telemetry = configure_from_settings(app)
if telemetry is not None and telemetry.prometheus_sink is not None:
    app.mount_metrics(telemetry.prometheus_sink.handler)
```

```bash
HYPER_TELEMETRY_ENABLED=1
```

`configure_from_settings` installs the telemetry middleware, starts the drain
worker and registers the shutdown hook. It returns `None` while telemetry is
off — the default — so those lines are also what keeps the endpoint off a
process that is not measuring. `mount_metrics` gates the scrape — the token,
the Prometheus configuration and the refused-scrape audit are on
[Metrics](metrics.md#the-scrape-rule).

The series an operator watches first:

| Metric                                             | Type      | Description                                                                                           |
| -------------------------------------------------- | --------- | ----------------------------------------------------------------------------------------------------- |
| `hyperdjango_http_requests_total`                  | counter   | Requests by method, status and tenant kind                                                            |
| `hyperdjango_http_request_duration_seconds`        | histogram | Request latency, by method and tenant kind                                                            |
| `hyperdjango_native_responses_total`               | counter   | Responses the native server wrote                                                                     |
| `hyperdjango_native_connections_active`            | gauge     | Connections the native server is currently serving                                                    |
| `hyperdjango_pool_total_connections`               | gauge     | Connections the pool holds                                                                            |
| `hyperdjango_pool_in_use_connections`              | gauge     | Connections currently checked out                                                                     |
| `hyperdjango_pool_available_connections`           | gauge     | Connections idle in the pool                                                                          |
| `hyperdjango_pool_waiters`                         | gauge     | Threads blocked waiting for one                                                                       |
| `hyperdjango_pool_timeouts`                        | counter   | Acquisitions that gave up waiting                                                                     |
| `hyperdjango_db_queries_total`                     | counter   | Queries executed                                                                                      |
| `hyperdjango_db_query_duration_seconds`            | histogram | Query latency, by statement kind                                                                      |
| `hyperdjango_db_slow_queries_total`                | counter   | Queries past the slow threshold, by kind                                                              |
| `hyperdjango_native_decode_failures_total`         | counter   | Result columns the driver could not decode — any value but zero is a failed query, never a quiet None |
| `hyperdjango_native_catalog_lookup_failures_total` | counter   | Catalogue lookups for a result column's type that failed; those columns went out through the fallback |
| `hyperdjango_query_cache_total`                    | counter   | Query-cache lookups by result                                                                         |
| `hyperdjango_telemetry_drain_age_seconds`          | gauge     | Seconds since the exporter last ran — the exporter's own liveness                                     |

[Metrics](metrics.md) lists the rest by subsystem; [Telemetry](telemetry.md) is
the full reference.

Pool health is a setting, not wiring. With `DB_HEALTHCHECK_ENABLED` on, the
database publishes `hyperdjango_db_pool_healthy` and its heartbeat latency
gauges, per pool alias:

```bash
HYPER_DB_HEALTHCHECK_ENABLED=1
HYPER_DB_HEALTHCHECK_INTERVAL_SECONDS=15
```

Prometheus scrape config:

```yaml
scrape_configs:
  - job_name: "hyperdjango"
    static_configs:
      - targets: ["localhost:8000"]
    metrics_path: "/metrics"
    scrape_interval: 15s
```

## Rate Limiting in Production

### Basic Rate Limiting

Apply global rate limiting to protect against abuse:

```python
from hyperdjango.ratelimit import RateLimitMiddleware, InMemoryRateLimitBackend

app.use(
    RateLimitMiddleware(
        backend=InMemoryRateLimitBackend(),
        max_requests=100,
        window_seconds=60,
        key_func=lambda r: r.client_ip,
    )
)
```

### RBAC Tiered Rate Limiting

For multi-tier SaaS applications, use `RuleBasedRateLimitMiddleware` with per-path, per-method, per-tier rules stored in PostgreSQL:

```python
from hyperdjango.ratelimit import RuleBasedRateLimitMiddleware

tiers = {
    "free": {"max_requests": 100, "window": 60},
    "pro": {"max_requests": 1000, "window": 60},
    "enterprise": {"max_requests": 10000, "window": 60},
}

mw = RuleBasedRateLimitMiddleware(
    tiers=tiers,
    default_tier="free",
    db=db,
    rules_cache_ttl_seconds=60,  # Reload rules from DB every 60 seconds
)
await mw.ensure_tables()

app.use(mw)
```

### Production Rule Configuration

Add rules via SQL or admin interface. Rules are evaluated by priority, lowest number first (the platform's rule: lower = more urgent):

```sql
-- Expensive report endpoint: 20 req/min, costs 5 units each, free tier only
INSERT INTO hyper_rate_limit_rules
  (name, path_pattern, method, tier, max_requests, window_seconds, cost, priority)
VALUES
  ('expensive-reports-free', '/api/reports*', 'GET', 'free', 20, 60, 5, 20);

-- Write API: 50 req/min for free tier
INSERT INTO hyper_rate_limit_rules
  (name, path_pattern, method, tier, max_requests, window_seconds, cost, priority)
VALUES
  ('write-api-free', '/api/*', 'POST', 'free', 50, 60, 1, 50);

-- Bulk import: 5 req/hour, all tiers, high cost
INSERT INTO hyper_rate_limit_rules
  (name, path_pattern, method, tier, max_requests, window_seconds, cost, priority)
VALUES
  ('bulk-import', '/api/import', 'POST', '*', 5, 3600, 10, 10);
```

Each rule gets its own counter — a user rate-limited on `/api/reports*` still has their full quota for other endpoints. Response headers include `X-RateLimit-Tier`, `X-RateLimit-Rule`, and `X-RateLimit-Cost`.

### Tier Assignment

Assign tiers via the `rate_limit_tier` column on `hyper_groups`:

```sql
UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE name = 'paid_users';
```

Users inherit the highest tier from their group memberships. Tier lookups are cached per-request.

See [Rate Limiting](ratelimit.md) for the full rule model reference, matching logic, and cache management.

## Connection Pool Health

### Background Heartbeat

The `PoolHeartbeat` periodically validates connections and tracks latency:

```python
from hyperdjango.pool import PoolHeartbeat

heartbeat = PoolHeartbeat(
    db,
    interval_seconds=15,  # Check every 15 seconds
    failure_threshold=3,  # 3 consecutive failures → unhealthy
)
heartbeat.start()

stats = heartbeat.stats()
# HeartbeatStats(running=True, healthy=True, avg_latency_ms=0.3, ...)
```

Nothing has to be registered for the metrics: `Database` publishes a running
heartbeat's verdict and latency as `hyperdjango_db_pool_healthy` and its
siblings from a sampler the telemetry drain calls once per tick, so the series
appear on `/metrics` as soon as telemetry is enabled.

The heartbeat detects dead connections, network partitions, and server restarts. It logs state transitions (healthy→unhealthy→recovered) and tracks latency percentiles (avg, p99).

### Pool Tuning

```python
db = Database("postgres://localhost/mydb", min_size=2, max_size=32)

# Monitor pool utilization
stats = db.pool_stats()
# {"total": 32, "available": 28, "in_use": 4, "thread_owned": 2}
```

See [Performance](performance.md) for pool tuning and slow query logging.
